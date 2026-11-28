#!/usr/bin/env python3
from contextlib import contextmanager, nullcontext
from glob import glob
from json import load
from os import fsync, major, makedirs, minor, replace, scandir, stat, sync, unlink
from os.path import basename, dirname, exists, isdir, isfile, islink, join, realpath
from re import fullmatch
from shutil import disk_usage
from struct import unpack_from
from subprocess import run
from tempfile import NamedTemporaryFile, TemporaryDirectory
from time import sleep
from urllib.parse import urlsplit
from zipfile import ZipFile
from bootenv import commitEnv
from c20bootorder import C20BootOrder
from c20install import C20Install
from recovery import RecoveryMenu
from rescueimage import downloadInstallArchive, openInstallSource, rescueImageUrl
from slotimage import SLOTS, restoreSlot, slotMembers, slotMount
from storage import backupSources, backupSpace, digest, plain, removeOrmRequest, restoreVerifiedDevices, textFile, verifyBackupFiles, writeBackup


BLOCK = "/sys/class/block"
FOLDER = "gtcombo-backups"
SECTIONS = (
	("Back up eMMC", "Save the complete internal eMMC user area and both hardware boot areas. Each backup segment is read back and verified."),
	("Restore backup", "Verify or restore a complete backup of this receiver, or compare its two hardware boot areas."),
	("Prepare SD storage", "Use spare space after the two recovery partitions for a FAT32 backup partition."),
	("System information", "Show the Ethernet IPv4 address, time synchronisation and backup storage information."),
	("Power", "Restart or power off the receiver."),
	("SD boot order", "Choose whether a normal cold start tries the C20 SD card first."),
	("Install Enigma2", "Install Enigma2 on internal eMMC or select a slot for a C20 flash or backup ZIP."),
	("Multiboot", "Choose the internal boot slot or start recovery from the boot menu.")
)


def sectorCount(name):
	return int(textFile(join(BLOCK, name, "size")))


def mmcType(name):
	path = join(BLOCK, name, "device/type")
	return textFile(path) if exists(path) else ""


def recoveryCard():
	with open("/proc/device-tree/compatible", "rb") as source:
		if b"gtmedia,gt-combo" not in source.read().split(b"\0"):
			raise ValueError("This recovery requires a GTMedia GT Combo C20.")
	root = stat("/").st_dev
	node = realpath(f"/sys/dev/block/{major(root)}:{minor(root)}")
	if "root=/dev/ram0" in textFile("/proc/cmdline").split() and not exists(join(node, "partition")):
		return None
	card = basename(dirname(node))
	if not fullmatch(r"mmcblk\d+", card) or mmcType(card) != "SD" or basename(node) != f"{card}p2":
		raise ValueError("Start this C20 recovery from the SD card.")
	return card


def mountedDevices():
	with open("/proc/self/mountinfo") as mounts:
		return {realpath(join("/sys/dev/block", line.split()[2])) for line in mounts}


def internalStorage():
	card = recoveryCard()
	candidates = [basename(path) for path in glob(join(BLOCK, "mmcblk*")) if fullmatch(r"mmcblk\d+", basename(path)) and mmcType(basename(path)) == "MMC"]
	if len(candidates) != 1 or candidates[0] == card:
		raise ValueError("Cannot identify a unique internal eMMC.")
	disk = candidates[0]
	parent = realpath(join(BLOCK, disk))
	devices = {key: join("/dev", disk + suffix) for key, suffix in (("emmc", ""), ("boot0", "boot0"), ("boot1", "boot1"))}
	sizes = {key: sectorCount(basename(device)) * 512 for key, device in devices.items()}
	for path in mountedDevices():
		if path == parent or path.startswith(parent + "/"):
			raise ValueError("A partition of the internal eMMC is mounted.")
	cid = textFile(join(parent, "device/cid")).lower()
	if not fullmatch("[0-9a-f]{32}", cid) or min(sizes.values()) <= 0:
		raise ValueError("Cannot read the eMMC identity or size.")
	layout = {}
	for path in glob(join(parent, "*")):
		if exists(join(path, "partition")):
			layout[basename(path)] = {"start": int(textFile(join(path, "start"))), "sectors": int(textFile(join(path, "size")))}
	return card, cid, devices, sizes, layout


def dataTargets(card):
	mounted = mountedDevices()
	result = []
	for path in sorted(glob(join(BLOCK, "*"))):
		name = basename(path)
		device = realpath(path)
		if not exists(join(path, "partition")) or device in mounted:
			continue
		if (basename(dirname(device)) == card and name == f"{card}p3") or any(fullmatch(r"usb\d+", item) for item in device.split("/")):
			result.append(name)
	return result


def fsType(name):
	result = run(("/sbin/blkid", "-p", "-o", "value", "-s", "TYPE", join("/dev", name)), capture_output=True, text=True)
	if result.returncode == 8:
		raise ValueError(f"{name}: conflicting filesystem signatures. Check this partition on your PC.")
	if result.returncode and (result.returncode != 2 or result.stderr.strip()):
		raise OSError(f"Cannot read {name}: {result.stderr.strip() or f'blkid exited with status {result.returncode}'}")
	return result.stdout.strip() if result.returncode == 0 else ""


@contextmanager
def mountPartition(name, writable=False, boot=False):
	card = recoveryCard()
	if not (boot and name == f"{card}p1") and name not in dataTargets(card):
		raise ValueError("The selected removable partition is unavailable.")
	kind = fsType(name)
	if not kind:
		raise ValueError(f"{name}: no filesystem identified. Check the partition on your PC. ORM supports FAT, exFAT and ext4.")
	if kind not in ("vfat", "exfat", "ext4"):
		raise ValueError(f"{name} contains {kind}. Choose a FAT, exFAT or ext4 partition.")
	path = "/run/c20-boot" if boot else "/run/c20-data"
	makedirs(path, exist_ok=True)
	options = ("rw" if writable else "ro") + ",nodev,nosuid,noexec"
	if not writable and kind == "ext4":
		options += ",noload"
	run(["mount", "-t", kind, "-o", options, join("/dev", name), path], check=True)
	try:
		yield path
	finally:
		run(["umount", path], check=True)


def prepareCard(card, required):
	if card != recoveryCard() or textFile(join(BLOCK, card, "queue/logical_block_size")) != "512":
		raise ValueError("Cannot identify the 512-byte-sector recovery SD card.")
	node = join("/dev", card)
	with open(node, "rb") as disk:
		mbr = disk.read(512)
	first, second, third, fourth = (mbr[i:i + 16] for i in range(446, 510, 16))
	start, count = unpack_from("<II", second, 8)
	bootStart, bootSize = unpack_from("<II", first, 8)
	if mbr[510:] != b"\x55\xaa" or first[0] != 128 or first[4] != 14 or bootStart != 2048 or bootSize not in (131072, 524288) or second[4] != 131 or start != bootStart + bootSize or count != sectorCount(f"{card}p2") or any(fourth):
		raise ValueError("The SD card layout differs from the C20 recovery image.")
	dataStart = (start + count + 2047) // 2048 * 2048
	dataSize = min(sectorCount(card), 0x100000000) - dataStart
	if dataSize * 512 < required:
		raise ValueError("There is too little unused space on this card. Connect a USB data drive.")
	data = f"{card}p3"
	with mountPartition(f"{card}p1", writable=True, boot=True) as boot:
		if not isfile(join(boot, "C20-ORM.ID")):
			raise ValueError("The C20 recovery marker is missing from the SD card.")
		pending = join(boot, "C20-PREP.TMP")
		intent = f"{textFile(join(BLOCK, card, 'device/cid'))} {dataStart} {dataSize}"
		if any(third) and not (isfile(pending) and textFile(pending) == intent and third[4] == 12 and unpack_from("<II", third, 8) == (dataStart, dataSize)):
			raise ValueError("A third partition already exists. Use it under Back up eMMC or connect a USB drive.")
		if not any(third):
			with open(pending, "w") as marker:
				marker.write(intent)
				marker.flush()
				fsync(marker.fileno())
			sync()
			run(["sfdisk", "--no-reread", "--no-tell-kernel", "--wipe", "never", "--wipe-partitions", "never", "-N", "3", node], input=f"start={dataStart}, size={dataSize}, type=c\n", text=True, check=True)
		with open(node, "rb") as disk:
			updated = disk.read(512)
		if updated[:478] != mbr[:478] or updated[494:] != mbr[494:] or updated[482] != 12 or unpack_from("<II", updated, 486) != (dataStart, dataSize):
			raise ValueError("Could not verify the SD partition table.")
		if not exists(join(BLOCK, data)):
			run(["partx", "--add", "--nr", "3", node], check=True)
		for attempt in range(20):
			if exists(join("/dev", data)):
				break
			sleep(.1)
		if data not in dataTargets(card) or int(textFile(join(BLOCK, data, "start"))) != dataStart or sectorCount(data) != dataSize:
			raise ValueError("The new SD partition could not be verified.")
		if fsType(data) != "vfat":
			run(["mkfs.vfat", "-F", "32", "-n", "GTCBACKUP", join("/dev", data)], check=True)
		with mountPartition(data):
			pass
		unlink(pending)


class C20Menu(RecoveryMenu):
	def homeSections(self):
		sections = list(SECTIONS)
		if C20Install.installed():
			sections[5] = ("SD boot locked on", "Recovery SD has priority so you can recover an unbootable internal system.")
			sections[7] = ("Multiboot locked on", "Choose an internal slot. The boot menu stays enabled while Enigma2 is installed.")
		return sections

	@staticmethod
	def ethernetStatus():
		interfaces = sorted(glob("/sys/class/net/eth*"))
		if not interfaces:
			return "Ethernet adapter unavailable"
		linked = []
		for path in interfaces:
			name = basename(path)
			try:
				if textFile(join(path, "carrier")) != "1":
					continue
			except OSError:
				continue
			linked.append(name)
			result = run(("/sbin/ip", "-4", "addr", "show", "dev", name), capture_output=True, text=True)
			if result.returncode:
				continue
			for line in result.stdout.splitlines():
				fields = line.split()
				if len(fields) >= 2 and fields[0] == "inet":
					return f"Ethernet IPv4 ({name}): {fields[1].split('/')[0]}"
		return f"Ethernet ({', '.join(linked)}): waiting for DHCP" if linked else "Ethernet: no link detected"

	def showSystemInfo(self):
		try:
			card, _, _, sizes, _ = internalStorage()
			origin = f"Running from SD: {card}" if card else "Running from internal recovery (RAM)"
			storageInfo = f"{origin}\nInternal eMMC: {sizes['emmc'] / 1e9:.2f} GB\nHardware boot areas: {sizes['boot0']:,} and {sizes['boot1']:,} bytes\nSpace required: {backupSpace(sizes) / 1e9:.2f} GB"
		except (OSError, ValueError) as error:
			storageInfo = str(error)
		while True:
			clock = "NTP synchronised (UTC)" if exists("/run/gtx-network/synchronised") else "Waiting for NTP (UTC)"
			if self.choose("System information", ["Back", "Refresh"], f"{self.ethernetStatus()}\n{clock}\n{storageInfo}") != 1:
				return

	def bootOrder(self, card, cid, devices, layout):
		if C20Install.installed() or C20Install.internalBootCommand(devices):
			self.choose("SD boot locked on", ["Back"], "Internal Enigma2 needs SD recovery available at power-on.")
			return
		if not card:
			raise ValueError("Boot the recovery SD to change Android boot order.")
		before = C20BootOrder.read(devices, layout)
		_, _, enabled, currentPair = C20BootOrder.settings(before)
		args = textFile("/proc/cmdline").split()
		with mountPartition(f"{card}p1", boot=True) as boot:
			partuuid = textFile(join(boot, "GTC20SD.ID"))
			if not fullmatch("[0-9a-f]{8}-02", partuuid) or f"root=PARTUUID={partuuid}" not in args:
				raise ValueError("Start from the C20 SD card that you want to configure.")
			if textFile(join(boot, "gtc20", f"{partuuid[:8]}.id")) != partuuid:
				raise ValueError("The SD boot identifier does not match this image.")
		if enabled:
			labels = ["Back", "Restore Android boot order"]
			if currentPair and currentPair != partuuid:
				labels.append("Use this SD image first")
			description = f"SD first is enabled for image {currentPair}." if currentPair else "SD first is enabled for C20 SD images."
		else:
			labels = ["Back", "Enable SD first"]
			description = "Android is the normal cold-start target."
		selected = self.choose("SD boot order", labels, description)
		if not selected:
			return
		enable = not enabled or selected == 2
		pair = None if "gtcombo.sdpartuuid=1" in args else partuuid
		after = C20BootOrder.change(before, enable, pair)
		detail = "A cold start will try a C20 SD image first, then internal Android." if enable else "A cold start will use the original Android boot order."
		if enable and pair:
			detail = "This firmware will try this SD image first, then Android. Select a new image here if you replace the SD image."
		if self.choose("Save boot order?", ["Cancel", "Save boot order"], f"{detail}\nConfirm your eMMC backup has finished. The current boot settings will also be saved on the SD card.") != 1:
			return
		with mountPartition(f"{card}p1", writable=True, boot=True) as boot:
			C20BootOrder.saveSnapshot(boot, cid, before)
		commitEnv("/dev/env", before, after)
		self.choose("Boot order saved", ["Back"], "Settings read back from eMMC. Power off and test a cold start.")

	@contextmanager
	def startupMount(self, writable=False):
		internalStorage()
		if not C20Install.installed():
			raise ValueError("Install Enigma2 on the internal eMMC first.")
		path = "/run/c20-startup"
		makedirs(path, exist_ok=True)
		run(("mount", "-t", "vfat", "-o", ("rw" if writable else "ro") + ",nodev,nosuid,noexec", "/dev/mmcblk0p1", path), check=True)
		try:
			yield path
		finally:
			run(("umount", path), check=True)

	def slotMenu(self):
		if not C20Install.installed():
			self.choose("Multiboot", ["Back"], "Install Enigma2 on eMMC to enable the boot menu and eight internal slots.")
			return
		with self.startupMount() as path:
			titles = {}
			title = ""
			for line in textFile(join(path, "bootconfig.txt")).splitlines():
				if line.startswith("[") and line.endswith("]"):
					title = line[1:-1]
				elif line.startswith("cmd="):
					titles[line[4:]] = title
			records = [textFile(plain(join(path, f"STARTUP_{slot}"))) for slot in SLOTS]
			active = textFile(plain(join(path, "STARTUP")))
		with slotMount(parent="/run") as path:
			occupied = {slot for slot in SLOTS if isfile(join(path, f"linuxrootfs{slot}", "usr/bin/enigma2"))}
		labels = [f"Slot {slot}: " + ((titles.get(record) or "Enigma2") if slot in occupied else "Empty") + (" (selected)" if record == active else "") for slot, record in zip(SLOTS, records)]
		choice = self.choose("Multiboot locked on", ["Back", *labels], "Choose the default for the next internal start. Install or replace slot images under Install Enigma2.")
		if choice and choice not in occupied:
			self.choose("Empty slot", ["Back"], "Install a C20 image in this slot first.")
			return
		if choice and self.choose("Change default slot?", ["Cancel", "Use this slot"], labels[choice - 1]) == 1:
			with self.startupMount(writable=True) as path:
				selected = textFile(plain(join(path, f"STARTUP_{choice}")))
				if selected != records[choice - 1] or f"rootsubdir=linuxrootfs{choice}" not in selected.split():
					raise ValueError("The selected startup record changed.")
				with NamedTemporaryFile(dir=path, delete=False) as target:
					target.write((selected + "\n").encode("ascii"))
					target.flush()
					fsync(target.fileno())
				replace(target.name, join(path, "STARTUP"))
			self.choose("Default slot saved", ["Back"], labels[choice - 1])

	def installSelection(self, sourceMount, filename):
		card = recoveryCard()
		def bootMount(writable=False):
			return mountPartition(f"{card}p1", writable=writable, boot=True)

		with sourceMount() as medium:
			path = plain(join(medium, filename))
			if path.lower().endswith(".zip"):
				with ZipFile(path) as archive:
					slotImage = slotMembers(archive, "gtcombo") is not None
				if slotImage:
					if not C20Install.installed():
						self.choose("First installation", ["Back"], "Choose the C20 eMMC disk IMG or its ZIP to replace Android. A flash or backup ZIP installs into an existing slot.")
						return
					slot = self.choose("Choose internal slot", ["Back", *[f"Slot {x}" for x in SLOTS]])
					if not slot:
						return
					note = "Slot 1 also updates the shared kernel." if slot == 1 else "The shared kernel is kept."
					if self.choose(f"Replace slot {slot}?", ["Cancel", "Install in this slot"], f"{filename}\nThis replaces the contents of slot {slot}. {note}") == 1:
						self.runTask(restoreSlot, path, slot, model="gtcombo", compatible=b"gtmedia,gt-combo", checkLayout=C20Install.installed)
						self.choose("Slot installed", ["Back"], f"Choose slot {slot} in the boot menu.")
					return
		if not card:
			raise ValueError("Boot from your recovery SD for a complete eMMC installation.")
		plan = C20Install.plan(bootMount)
		C20Install.receiver(internalStorage(), plan)
		with sourceMount() as medium, openInstallSource(plain(join(medium, filename)), plan["size"]) as image:
			self.runTask(C20Install.verifySource, image, plan)
		if self.choose("Erase internal storage?", ["Cancel", "Erase and install Enigma2"], f"{filename}\nAndroid, its apps, settings and files, and any existing Enigma2 slots will be erased. This receiver's factory data will be saved on the recovery SD first.") == 1:
			self.runTask(C20Install.install, internalStorage, sourceMount, filename, bootMount, plan)
			self.choose("Enigma2 installed", ["Back"], "The written data was read back. Power off, remove the SD card and start the receiver to open the internal boot menu.")

	def enigmaImage(self):
		card = recoveryCard()
		action = self.choose("Install Enigma2", ["Back", "Download C20 image", "Choose a local image"], "Use the complete C20 eMMC image for first installation. Flash and backup ZIPs can be installed into an existing internal slot.")
		if action == 1:
			url = self.runTask(rescueImageUrl, urlList=C20Install.FEED)
			filename = basename(urlsplit(url).path)
			if not filename.lower().endswith((".zip", ".img")):
				raise ValueError("The C20 feed must point to an IMG or ZIP file.")
			if self.choose("Download image?", ["Cancel", "Download"], filename) == 1:
				with TemporaryDirectory(dir="/tmp") as directory:
					path = self.runTask(downloadInstallArchive, url, directory)
					replace(path, join(directory, filename))
					self.installSelection(lambda: nullcontext(directory), filename)
		elif action == 2:
			targets = ([f"{card}p1"] if card else []) + dataTargets(card)
			if not targets:
				raise ValueError("Connect a C20 image on a USB data drive.")
			index = self.choose("Choose image storage", ["Back", *targets])
			if not index:
				return
			name = targets[index - 1]
			def sourceMount():
				return mountPartition(name, boot=bool(card and name == f"{card}p1"))
			with sourceMount() as path, scandir(path) as directory:
				files = sorted(x.name for x in directory if x.is_file(follow_symlinks=False) and x.name.lower().endswith((".img", ".zip")) and x.name.lower() not in ("kernel.img", "dtb.img"))
			if not files:
				raise ValueError("Place the C20 image ZIP or IMG in the top directory of the selected drive.")
			selected = self.choose("Choose C20 image", ["Back", *files])
			if selected:
				self.installSelection(sourceMount, files[selected - 1])

	def backupActions(self, directory, cid, sizes, devices):
		with open(plain(join(directory, "backup.json"))) as source:
			if load(source).get("board") != "gtcombo":
				raise ValueError("Select a backup made on this GT Combo C20.")
		files = backupSources(directory, cid, sizes)
		action = self.choose("Backup actions", ["Back", "Verify only", "Restore complete eMMC", "Hardware boot areas"], basename(directory))
		if not action:
			return
		if action == 1:
			self.runTask(verifyBackupFiles, files)
			self.choose("Backup verified", ["Back"], basename(directory))
			return
		if action == 3:
			choice = self.choose("Hardware boot areas", ["Back", "Compare with backup", "Restore boot0", "Restore boot1", "Restore both"])
			if not choice:
				return
			areas = ("boot0", "boot1") if choice in (1, 4) else ("boot0",) if choice == 2 else ("boot1",)
			files = {key: files[key] for key in areas}
			if choice == 1:
				self.runTask(verifyBackupFiles, files)
				lines = [f"{key}: " + ("matches backup" if digest(devices[key]) == files[key][0][2] else "differs from backup") for key in areas]
				self.choose("Hardware boot comparison", ["Back"], "\n".join(lines))
				return
		target = ", ".join(files) if action == 3 else "the internal system, all slots and both boot areas"
		if self.choose("Restore this receiver?", ["Cancel", "Restore and verify"], f"This replaces {target} with {basename(directory)}.") != 1:
			return
		self.runTask(verifyBackupFiles, files)
		if internalStorage()[1:4] != (cid, devices, sizes):
			raise ValueError("The target eMMC changed during verification.")
		loaders = {C20Install.loader(segments[0][0]) for name, segments in files.items() if name in ("boot0", "boot1")}
		if len(loaders) != 1:
			raise ValueError("The backup has differing or missing C20 hardware bootloader copies.")
		def matchingLoader(path):
			try:
				return C20Install.loader(path) in loaders
			except ValueError:
				return False
		self.runTask(restoreVerifiedDevices, files, devices, "emmc", loaderCheck=matchingLoader)
		self.choose("Restore verified", ["Back"], "The restored data was read back from this eMMC. Power off before using the restored system.")

	def operation(self):
		if self.section == 3:
			self.showSystemInfo()
			return
		if self.section == 4:
			action = self.choose("Power", ["Back", "Restart", "Power off"])
			if action in (1, 2):
				sync()
				run(["reboot" if action == 1 else "poweroff", "-f"], check=True)
			return
		card, cid, devices, sizes, layout = internalStorage()
		if self.section == 6:
			self.enigmaImage()
			return
		if self.section == 7:
			self.slotMenu()
			return
		if self.section == 5:
			self.bootOrder(card, cid, devices, layout)
			return
		required = backupSpace(sizes)
		if self.section == 2:
			if not card:
				raise ValueError("Boot the C20 recovery SD to prepare its free space.")
			if self.choose("Prepare SD backup storage?", ["Cancel", "Create backup partition"], "Create a FAT32 data partition in unused space after this recovery image. You can also use an existing USB data drive.") == 1:
				self.runTask(lambda progress: prepareCard(card, required))
				self.choose("Storage ready", ["Back"], "Select the SD data partition under Back up eMMC.")
			return
		parts = dataTargets(card)
		if not parts:
			raise ValueError(f"Prepare SD storage or connect a USB drive. This receiver needs {required / 1e9:.2f} GB free.")
		labels = [f"{'SD card' if name == f'{card}p3' else 'USB'}   {name}   {sectorCount(name) * 512 / 1e9:.2f} GB" for name in parts]
		index = self.choose("Choose backup storage", ["Back", *labels])
		if not index:
			return
		name = parts[index - 1]
		with mountPartition(name) as medium:
			if self.section == 1:
				base = join(medium, FOLDER)
				dirs = sorted(path for path in glob(join(base, "*")) if not islink(base) and isdir(path) and not islink(path) and not path.endswith(".partial") and isfile(join(path, "backup.json")))
				if not dirs:
					raise ValueError("No complete C20 backup was found.")
				selected = self.choose("Select C20 backup", ["Back", *[basename(path) for path in dirs]])
				if selected:
					self.backupActions(dirs[selected - 1], cid, sizes, devices)
				return
			free = disk_usage(medium).free
		if free < required:
			raise ValueError(f"This drive has {free / 1e9:.2f} GB free. The backup needs {required / 1e9:.2f} GB.")
		if self.choose("Back up this receiver?", ["Cancel", "Start backup"], f"{labels[index - 1]}\n{free / 1e9:.2f} GB free. Required: {required / 1e9:.2f} GB. Keep the receiver and drive connected until verification finishes.") == 1:
			with mountPartition(name, writable=True) as medium:
				def save(progress):
					return writeBackup(medium, progress, cid, sizes, devices, FOLDER, f"C20-{cid}", {"board": "gtcombo", "partitionSectors": layout})
				result = self.runTask(save)
			self.choose("Backup written and verified", ["Back"], join(FOLDER, result))


if __name__ == "__main__":
	menu = C20Menu()
	for arg in textFile("/proc/cmdline").split():
		if arg.startswith("gtx.ormonce=") and C20Install.installed():
			with menu.startupMount(writable=True) as startup:
				removeOrmRequest(startup, arg.removeprefix("gtx.ormonce="))
	menu.showMenu()

