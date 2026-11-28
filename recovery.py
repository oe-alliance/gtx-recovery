#!/usr/bin/python3.14
from ctypes import CDLL, POINTER, c_char_p, c_int
from fcntl import LOCK_EX, LOCK_NB, flock
from ftplib import Error as FtpError
from glob import glob
from http.client import HTTPException
from os import O_NONBLOCK, O_RDONLY, close, open as osOpen, read, scandir, uname
from os.path import basename, dirname, exists, isdir, join, realpath
from queue import Empty, SimpleQueue
from select import select
from shutil import disk_usage
from struct import Struct
from subprocess import CalledProcessError, run
from sys import argv
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.parse import urlsplit
from zipfile import BadZipFile
from backupspace import autoPrepareSpace, prepareSpace
from bootenv import decodeEnv, makeEnv
from emmcinstall import EMMC_PLAN, checkInstallImage, installEmmcImage
from rescueimage import downloadInstallArchive, downloadRescueImage, rescueImageUrl
from slotimage import internalSlots, isSlotImage, restoreSlot
from storage import BOOT_AREAS, BOOT_LOCK_REASON, backupSpace, blockSizes, bootFlags, changeBoot, checkBootMedium, compareBootAreas, consumeOrmRequest, currentEnv, internalEnigma2, prepareSystemMenu, readMenuAssets, restoreBackup, saveBackup, targetBoard, textFile, usbMount, usbPartitions, verifyBackup


SECTIONS = (
	("Back up eMMC", "Back up the internal system and both boot areas. Use this drive's large data partition or connect a second drive to the blue USB 3 port. Each segment is read back and checked."),
	("Restore backup", "Verify a saved backup or restore the complete internal system of this receiver. Restoring replaces its current contents."),
	("Install Enigma2", "Installing to internal eMMC erases Android, its apps, settings and files. Make a full eMMC backup to USB if you want to restore Android later."),
	("USB boot", "Start the receiver from a bootable USB drive."),
	("Prepare USB drive", "The first start prepares space for backups on a freshly written recovery drive. Use Back up eMMC to save the receiver to its large data partition."),
	("System information", "View the detected board, Linux kernel, eMMC geometry, memory, USB storage and boot settings."),
	("Multiboot", "Show the Enigma2 slot menu at startup."),
	("Power", "Restart the receiver or power it off to change USB drives.")
)


def partitionName(name):
	root = realpath(join("/sys/class/block", name))
	vendor = textFile(join(dirname(root), "device/vendor"))
	model = textFile(join(dirname(root), "device/model"))
	size = int(textFile(join(root, "size"))) * 512 / 1024 ** 3
	parent = dirname(root)
	while parent != dirname(parent) and not exists(join(parent, "idVendor")):
		parent = dirname(parent)
	rate = textFile(join(parent, "speed")) if exists(join(parent, "speed")) else ""
	speed = f"   USB {rate} Mbit/s" if rate else ""
	return f"{name}   {vendor} {model}   {size:.1f} GiB{speed}"


def readBootSettings():
	raw, _, atv = currentEnv()
	settings = decodeEnv(raw)
	usb, multiboot = bootFlags(settings)
	makeEnv(raw, usb, atv, menu=multiboot)  # Validate the boot configuration before offering changes.
	return settings, usb, atv, multiboot


def systemInfo():
	info = [textFile("/proc/device-tree/model").rstrip("\0"), f"Linux {uname().release}   {uname().machine}"]
	with open("/proc/meminfo") as source:
		memory = next(line for line in source if line.startswith("MemTotal:"))
	info.append(f"Available to Linux: {int(memory.split()[1]) // 1024} MiB RAM")
	for name in ("mmcblk0", "mmcblk0boot0", "mmcblk0boot1"):
		size = int(textFile(join("/sys/class/block", name, "size"))) * 512
		info.append(f"{name}   {size:,} bytes")
	try:
		settings, usb, atv, menuEnabled = readBootSettings()
		info.append(f"USB first: {'on' if usb else 'off'}   Internal boot: {'OpenATV' if atv or b'gtx_emmc' in settings else 'factory'}")
		info.append(f"Multiboot menu: {'on' if menuEnabled else 'off'}")
	except (OSError, ValueError):
		info.append("Boot environment unavailable")
	if exists("/run/gtx-network/lease"):
		info.append(f"Ethernet: {textFile('/run/gtx-network/lease')}")
	info.append("Time: NTP synchronised (UTC)" if exists("/run/gtx-network/synchronised") else "Time: waiting for NTP")
	return "\n".join(info + [partitionName(name) for name in usbPartitions()])


class RecoveryMenu:
	event = Struct("@llHHi")

	def __init__(self):
		self.ui = CDLL("/usr/lib/libgtx-recovery-ui.so")
		self.ui.gtxMenu.argtypes = [c_int, c_char_p, c_char_p, POINTER(c_char_p), c_int, c_int]
		self.ui.gtxSections.argtypes = [POINTER(c_char_p), c_int]
		self.ui.gtxHomeTitle.argtypes = [c_int, c_char_p, c_char_p]
		self.ui.gtxProgress.argtypes = [c_int, c_char_p, c_int]
		if not self.ui.gtxOpen():
			raise OSError("Could not open the HDMI framebuffer.")
		with open("/run/orm-frame-ready", "wb"):
			pass
		self.section = 0
		self.devices = {}

	def key(self):
		while True:
			self.ui.gtxTick()
			for path in glob("/dev/input/event*"):
				if path not in self.devices:
					try:
						self.devices[path] = osOpen(path, O_RDONLY | O_NONBLOCK)
					except OSError:
						continue
			ready, _, _ = select(list(self.devices.values()), [], [], 0.25)
			for fd in ready:
				try:
					data = read(fd, self.event.size)
					if len(data) != self.event.size:
						raise OSError("Input device disconnected.")
				except OSError:
					path = next(x for x in self.devices if self.devices[x] == fd)
					close(self.devices.pop(path))
					continue
				_, _, kind, code, value = self.event.unpack(data)
				if kind == 1 and (value == 1 or (value == 2 and code in (103, 108))):
					return code

	def choose(self, title, labels, body="", home=False, initial=0):
		index = self.section if home else initial
		sections = self.homeSections()
		names = (c_char_p * len(sections))(*(x[0].encode() for x in sections))
		self.ui.gtxSections(names, len(names))
		options = names if home else (c_char_p * len(labels))(*(label.encode() for label in labels))
		while True:
			if home:
				self.ui.gtxHomeTitle(index, names[index], sections[index][1].encode())
			else:
				self.ui.gtxMenu(self.section, title.encode(), body.encode(), options, len(labels), index)
			code = self.key()
			if code in (103, 108):
				index = (index + (1 if code == 108 else -1)) % len(options)
			elif code in (28, 96, 352):
				return index
			elif code in (1, 158, 174) and not home:
				return None

	def progress(self, message):
		print(message, flush=True)
		last = message.split()[-1]
		value = int(last[:-1]) if last.endswith("%") and last[:-1].isdigit() else -1
		self.ui.gtxProgress(self.section, message.encode(), value)

	def runTask(self, operation, *args, **kwargs):
		updates = SimpleQueue()

		def work():
			try:
				result = operation(*args, progress=lambda message: updates.put(("progress", message)), **kwargs)
			except Exception as error:
				updates.put(("error", error))
			else:
				updates.put(("done", result))

		worker = Thread(target=work)
		worker.start()
		try:
			while True:
				self.ui.gtxTick()
				try:
					kind, value = updates.get(timeout=0.08)
				except Empty:
					continue
				if kind == "done":
					return value
				if kind == "error":
					raise value
				self.progress(value)
		finally:
			worker.join()

	@staticmethod
	def bootChoice(imageSelector, enabled, internal):
		name = "Multiboot" if imageSelector else "USB boot"
		if enabled is None:
			return f"{name} status unknown", None, "The receiver's boot settings could not be read or recognised."
		if enabled and internal:
			return f"{name} locked on", None, BOOT_LOCK_REASON
		status = f"{name} {'enabled' if enabled else 'disabled'}"
		action = f"{'Disable' if enabled else 'Enable'} {'multiboot' if imageSelector else 'USB boot'}"
		if imageSelector:
			detail = "The receiver will start the selected image directly." if enabled else "Choose an installed Enigma2 slot from the menu at startup."
		else:
			detail = "If you disable USB boot and the internal system fails to start, you cannot boot from the recovery stick." if enabled else "At power-on the receiver will try a bootable USB drive first, then the internal system."
		return status, action, detail

	def homeSections(self):
		try:
			settings, usb, _, multiboot = readBootSettings()
			internal = internalEnigma2(settings)
		except (OSError, ValueError, CalledProcessError):
			usb = multiboot = None
			internal = False
		sections = list(SECTIONS)
		for index, enabled in ((3, usb), (6, multiboot)):
			status, action, detail = self.bootChoice(index == 6, enabled, internal)
			sections[index] = (status, f"{action}\n{detail}" if action else detail)
		return sections

	def bootSettings(self, imageSelector):
		settings, usb, atv, menuEnabled = readBootSettings()
		enabled = menuEnabled if imageSelector else usb
		internal = internalEnigma2(settings)
		status, action, detail = self.bootChoice(imageSelector, enabled, internal)
		if action is None:
			self.choose(status, ["Back"], detail)
			return
		if self.choose(f"{action}?", ["Cancel", action], detail) != 1:
			return
		requested = not enabled
		for part in usbPartitions():
			if part[-1] not in "13" or not part[-2].isalpha():
				continue
			try:
				with usbMount(part) as medium:
					checkBootMedium(medium)
			except (OSError, ValueError, CalledProcessError):
				continue
			break
		else:
			raise ValueError("Connect the GTX recovery USB drive to save the previous boot settings.")
		if imageSelector and requested and b"gtx_emmc" not in settings:
			with usbMount(part) as medium:
				assets = readMenuAssets(medium)
			prepareSystemMenu(part, assets)
		with usbMount(part, writable=True) as medium:
			changeBoot(medium, usb if imageSelector else requested, atv, menu=requested if imageSelector else menuEnabled)
		status, _, _ = self.bootChoice(imageSelector, requested, internal)
		self.choose("Boot setting saved", ["Back"], f"{status}. The setting applies at the next start.")

	def enigmaImage(self):
		canInstall = exists(EMMC_PLAN)
		choices = ["Back", "Check for an image", "Use eMMC image on USB"]
		action = self.choose("Enigma2 image", choices, "For first-time installation choose the GTX disk IMG or its ZIP. For an existing Enigma2 slot choose a GTX flash or backup ZIP.")
		if action not in (1, 2):
			return
		if action == 1:
			url = self.runTask(rescueImageUrl)
			if urlsplit(url).path.lower().endswith(".zip"):
				if self.choose("Select image", ["Back", "Download image ZIP"], url) != 1:
					return
				with TemporaryDirectory(dir="/tmp", prefix="gtx-install-") as directory:
					path = self.runTask(downloadInstallArchive, url, directory)
					plan = self.selectInstall(path)
					if plan:
						self.finishInstall(None, basename(path), plan, directory)
				return
			if self.choose("Select image", ["Back", "Download to USB"], url) != 1:
				return
		parts = usbPartitions()
		if not parts:
			raise ValueError("Connect a USB drive containing the image or with space for the download.")
		selected = self.choose("Select USB partition", [partitionName(x) for x in parts], "Choose the data partition for the Enigma2 image.")
		if selected is None:
			return
		part = parts[selected]
		if action == 1:
			with usbMount(part, writable=True) as medium:
				checksum = self.runTask(downloadRescueImage, url, medium)
			if not canInstall:
				self.choose("Image saved to USB", ["Back"], f"gtx-rescue-download.img\nSHA-256: {checksum}")
				return
		with usbMount(part) as medium:
			if action == 2:
				with scandir(medium) as entries:
					files = sorted(x.path for x in entries if not x.name.startswith(".") and x.name.lower().endswith((".zip", ".img")) and x.is_file(follow_symlinks=False))
				if not files:
					raise ValueError("Place the GTX eMMC ZIP or IMG in the top directory of the selected USB partition.")
				imageIndex = self.choose("Choose eMMC image", [basename(x) for x in files])
				if imageIndex is None:
					return
				path = files[imageIndex]
			else:
				path = join(medium, "gtx-rescue-download.img")
			plan = self.selectInstall(path)
		if plan:
			self.finishInstall(part, basename(path), plan)

	def selectInstall(self, path):
		if isSlotImage(path):
			slots = internalSlots()
			if not slots:
				self.choose("First installation on internal storage", ["Back"], "This ZIP contains a kernel and root filesystem for an existing Enigma2 slot. To replace Android, choose the complete GTX disk IMG or the ZIP containing that IMG.")
				return
			index = self.choose("Choose internal Enigma2 slot", ["Back"] + [f"Slot {x}" for x in slots], basename(path))
			if not index:
				return
			slot = slots[index - 1]
			action = f"Replace slot {slot}"
			detail = "Slot 1 also installs the shared kernel used by every internal slot." if slot == 1 else "The shared kernel and the other slots are preserved."
			if self.choose(f"{action}?", ["Cancel", action], f"{basename(path)}\nThe contents of slot {slot} will be replaced. {detail}") == 1:
				self.runTask(restoreSlot, path, slot)
				self.choose("Slot installed", ["Back"], f"Choose slot {slot} in the boot menu to start the installed image.")
			return
		if not exists(EMMC_PLAN):
			raise ValueError("To install a complete disk image, start ORM from the GTX recovery USB drive.")
		plan = self.runTask(checkInstallImage, path)
		if self.choose("Erase Android from internal storage?", ["Cancel", "Erase Android and install Enigma2"], "All internal systems, apps, settings and files will be deleted. ORM first saves and checks this receiver's factory data on USB. For a full Android backup, cancel and choose Back up eMMC.") == 1:
			return plan
		return None

	def finishInstall(self, part, filename, plan, ramDirectory=None):
		self.runTask(installEmmcImage, part, filename, plan, ramDirectory=ramDirectory)
		self.choose("Enigma2 installed", ["Back"], "The eMMC data has been written and read back. Choose Power, turn the GTX off, remove the USB drive and start the receiver.")

	def operation(self):
		index = self.section
		if index == 5:
			self.choose("System information", ["Back"], systemInfo())
			return
		if index == 7:
			option = self.choose("Power", ["Back", "Restart", "Power off"])
			if option in (1, 2):
				run(["/bin/busybox", "reboot" if option == 1 else "poweroff", "-f"], check=True)
			return
		targetBoard()
		if index in (3, 6):
			self.bootSettings(index == 6)
			return
		if index == 2:
			self.enigmaImage()
			return
		if index == 0:
			autoPrepareSpace(self.progress)
		parts = usbPartitions()
		if index == 0:
			required = backupSpace(blockSizes())
			parts = [part for part in parts if int(textFile(join("/sys/class/block", part, "size"))) * 512 >= required]
			if not parts:
				raise ValueError(f"This receiver's backup needs {required / 1e9:.2f} GB free. Connect a larger external data drive.")
		if not parts:
			raise ValueError("No external USB partition was found.")
		selected = self.choose("Select backup destination" if index == 0 else "Select USB partition", [partitionName(name) for name in parts], SECTIONS[index][1])
		if selected is None:
			return
		name = parts[selected]
		if index == 4:
			if name.endswith("2") or name.endswith("1") and name[:-1] + "2" in parts:
				self.choose("USB partitions", ["Back"], "Use Back up eMMC to select the data partition and start a backup.")
				return
			if self.choose("Create backup storage?", ["Cancel", "Create FAT32 partition"], f"Create a new data partition after {name} on this recovery drive. Existing partitions are preserved.") == 1:
				self.choose("Backup storage ready", ["Back"], prepareSpace(name))
			return
		if index == 1:
			with usbMount(name) as medium:
				dirs = sorted(x for x in glob(join(medium, "gtx-backups", "*")) if isdir(x) and not x.endswith(".partial") and (exists(join(x, "backup.json")) or exists(join(x, "SHA256SUMS.txt"))))
				if not dirs:
					raise ValueError("No complete GTX backup was found on this partition.")
				selected = self.choose("Select backup", [basename(x) for x in dirs])
				if selected is None:
					return
				option = self.choose("Backup actions", ["Back", "Verify only", "Restore this receiver", "Hardware boot areas"], basename(dirs[selected]))
				if option == 1:
					self.runTask(verifyBackup, dirs[selected])
					self.choose("Backup verified", ["Back"])
				elif option == 2 and self.choose("Replace the entire internal eMMC?", ["Cancel", "Restore backup"], "The current internal system and both boot areas will be replaced.") == 1:
					self.runTask(restoreBackup, dirs[selected])
					self.choose("Restore verified", ["Back"])
				elif option == 3:
					action = self.choose("Hardware boot areas", ["Back", "Compare with backup", "Restore boot0", "Restore boot1", "Restore both"], "These are the two 4 MiB eMMC hardware boot areas. The main eMMC area holds the operating system and a separate bootloader copy.")
					if action == 1:
						self.choose("Boot area comparison", ["Back"], self.runTask(compareBootAreas, dirs[selected]))
					elif action in (2, 3, 4):
						areas = (BOOT_AREAS[0],) if action == 2 else (BOOT_AREAS[1],) if action == 3 else BOOT_AREAS
						names = " and ".join(x.removeprefix("mmcblk0") for x in areas)
						if self.choose(f"Restore {names}?", ["Cancel", f"Restore {names}"], "Verify the backup from this receiver, write the selected hardware boot area and read it back.") == 1:
							self.runTask(restoreBackup, dirs[selected], bootAreas=areas)
							self.choose("Restore verified", ["Back"], f"{names} matches this receiver's backup.")
			return
		if index == 0:
			with usbMount(name) as medium:
				free = disk_usage(medium).free
			if self.choose("Back up this receiver?", ["Cancel", "Start backup"], f"{partitionName(name)}\n{free / 1e9:.2f} GB free. This receiver's backup needs {required / 1e9:.2f} GB.") != 1:
				return
			with usbMount(name, writable=True) as medium:
				result = self.runTask(saveBackup, medium)
		self.choose("Completed", ["Back"], result)

	def menu(self):
		try:
			with open("/run/gtx-recovery.lock", "a") as lock:
				flock(lock, LOCK_EX | LOCK_NB)
				self.runTask(autoPrepareSpace, waitForUsb=True)
				for arg in textFile("/proc/cmdline").split():
					if arg.startswith("gtx.ormonce="):
						consumeOrmRequest(arg.removeprefix("gtx.ormonce="))
		except (OSError, ValueError, CalledProcessError) as error:
			print(str(error), flush=True)
			self.choose("Prepare USB drive", ["Continue"], str(error))
		self.showMenu()

	def showMenu(self):
		while True:
			self.section = self.choose("", (), home=True)
			try:
				with open("/run/gtx-recovery.lock", "a") as lock:
					flock(lock, LOCK_EX | LOCK_NB)
					self.operation()
			except (OSError, ValueError, KeyError, TypeError, EOFError, BadZipFile, CalledProcessError, FtpError, HTTPException) as error:
				print(str(error), flush=True)
				self.choose("Operation stopped", ["Back"], str(error))


if __name__ == "__main__":
	if argv[1:] == ["menu"]:
		RecoveryMenu().menu()
	elif argv[1:] == ["status"]:
		print(systemInfo())
	elif len(argv) == 3 and argv[1] == "backup":
		with open("/run/gtx-recovery.lock", "a") as lock:
			flock(lock, LOCK_EX | LOCK_NB)
			with usbMount(argv[2], writable=True) as medium:
				print(saveBackup(medium, lambda line: print(line, flush=True)), flush=True)
	else:
		print("gtx-recovery menu | status | backup USB_PARTITION")
