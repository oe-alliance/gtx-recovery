from contextlib import contextmanager
from datetime import datetime
from glob import glob
from hashlib import sha1, sha256
from json import dump, load
from os import fsync, makedirs, mkdir, rename, replace, unlink
from os.path import basename, dirname, exists, isdir, isfile, islink, join, realpath
from re import fullmatch
from shutil import disk_usage
from struct import pack, unpack_from
from subprocess import run
from tempfile import NamedTemporaryFile
from time import monotonic
from bootenv import EMMC_BOOT, ENV_SIZE, MENU_PREFIX, commitEnv, decodeEnv, makeEnv
from gtxuboot import bootCommand

try:
	from os import POSIX_FADV_DONTNEED, posix_fadvise
except ImportError:  # Windows file-backed regression tests.
	posix_fadvise = None


BOOT_AREAS = ("mmcblk0boot0", "mmcblk0boot1")
FACTORY_LOADER_SIZE = 1301872
FACTORY_LOADER_SHA256 = "cdf77f3e8b63ad9598631c354550ad0dcc722820606eafeb0ffba928319b2b79"
CHUNK = 1024 ** 3
BUFFER = 4 * 1024 ** 2
ENV = "/dev/env"
BOOT_LOCK_REASON = "Enigma2 is installed on internal eMMC. USB boot lets you start the recovery stick if an image fails. Multiboot lets you choose another slot or open recovery."


def textFile(path):
	with open(path, encoding="utf-8-sig") as source:
		return source.read().strip()


def blockSizes():
	sizes = {name: int(textFile(join("/sys/class/block", name, "size"))) * 512 for name in ("mmcblk0", *BOOT_AREAS)}
	if min(sizes.values()) <= 0:
		raise ValueError("Cannot read the internal eMMC size.")
	return sizes


def backupSpace(sizes):
	return sum(sizes.values()) + 8 * BUFFER


def targetBoard(factoryLayout=False):
	with open("/proc/device-tree/compatible", "rb") as source:
		if b"gtmedia,gtx-combo" not in source.read().split(b"\0"):
			raise ValueError("The device tree does not identify a GTMedia GTX Combo.")
	if factoryLayout:
		for name, part, start, sectors in (("env", 4, 1286144, 16384), ("boot", 11, 1564672, 32768), ("system", 18, 2764800, 3145728)):
			base = join("/sys/class/block/mmcblk0", name)
			if textFile(join(base, "dev")) != f"179:{part}" or int(textFile(join(base, "start"))) != start or int(textFile(join(base, "size"))) != sectors:
				raise ValueError("The internal partition layout differs from the GTX C21 factory layout.")
	with open("/proc/self/mountinfo", encoding="utf-8") as source:
		if any(line.split()[2].startswith("179:") for line in source):
			raise ValueError("An internal eMMC partition is mounted.")
	cid = textFile("/sys/class/block/mmcblk0/device/cid")
	if not fullmatch("[0-9a-fA-F]{32}", cid):
		raise ValueError("Cannot read the eMMC identity.")
	return cid.lower()


def usbPartitions():
	result = []
	for path in sorted(glob("/sys/class/block/sd*")):
		components = realpath(path).split("/")
		if exists(join(path, "partition")) and any(fullmatch("usb[0-9]+", item) for item in components) and "1-1.3" not in components and int(textFile(join(path, "size"))) > 0:
			result.append(basename(path))
	return result


@contextmanager
def usbMount(name, writable=False):
	if name not in usbPartitions():
		raise ValueError("The selected external USB partition is unavailable.")
	base = "/mnt/usb"
	makedirs(base, exist_ok=True)
	dev = join("/dev", name)
	probe = run(["/sbin/blkid", "-p", dev], capture_output=True, text=True, check=True).stdout
	kind = next((x for x in ("vfat", "exfat", "ext4") if f'TYPE="{x}"' in probe), None)
	if not kind:
		raise ValueError("Use a FAT32, exFAT or ext4 partition.")
	opts = ("rw" if writable else "ro") + ",nodev,nosuid,noexec"
	if kind == "ext4" and not writable:
		opts += ",noload"
	run(["/bin/busybox", "mount", "-t", kind, "-o", opts, dev, base], check=True)
	try:
		yield base
	finally:
		run(["/bin/busybox", "umount", base], check=True)


def plain(path):
	if realpath(path) != path or not isfile(path):
		raise ValueError(f"Expected a regular file: {basename(path)}")
	return path


def digest(path, length=None, advance=None):
	check = sha256()
	with open(path, "rb") as source:
		if posix_fadvise:
			posix_fadvise(source.fileno(), 0, length or 0, POSIX_FADV_DONTNEED)
		while length is None or length > 0:
			data = source.read(BUFFER if length is None else min(BUFFER, length))
			if not data:
				if length:
					raise OSError("Unexpected end of file.")
				break
			check.update(data)
			if advance:
				advance(len(data))
			if length is not None:
				length -= len(data)
	return check.hexdigest()


def copyBytes(source, target, size, advance=None):
	check = sha256()
	while size:
		data = source.read(min(size, BUFFER))
		if not data or target.write(data) != len(data):
			raise OSError("Incomplete data transfer.")
		size -= len(data)
		check.update(data)
		if advance:
			advance(len(data))
	return check.hexdigest()


def saveBackup(medium, progress):
	cid = targetBoard()
	sizes = blockSizes()
	return writeBackup(medium, progress, cid, sizes, {name: join("/dev", name) for name in sizes}, "gtx-backups", "GTX")


def writeBackup(medium, progress, cid, sizes, devices, folder, prefix, metadata=None):
	required = backupSpace(sizes)
	if disk_usage(medium).free < required:
		raise ValueError(f"The backup needs {required:,} bytes of free space.")
	base = join(medium, folder)
	if islink(base):
		raise ValueError("Invalid backup directory.")
	makedirs(base, exist_ok=True)
	final = join(base, f"{prefix}-{datetime.now():%Y%m%d-%H%M%S}")
	if exists(final):
		raise ValueError("A backup with this name already exists.")
	work = final + ".partial"
	mkdir(work)
	parts = {}
	total = 2 * sum(sizes.values())
	done = 0
	lastUpdate = 0

	def report():
		progress(f"{phase} {basename(path)}   {(done - phaseStart) // 1024 ** 2} / {partSize // 1024 ** 2} MiB   {done * 100 // total}%")

	def advance(count):
		nonlocal done, lastUpdate
		done += count
		now = monotonic()
		if now - lastUpdate >= 0.5:
			report()
			lastUpdate = now

	for name, size in sizes.items():
		hashes = []
		with open(devices[name], "rb") as source:
			for index, offset in enumerate(range(0, size, CHUNK)):
				path = join(work, f"{name}.{index:03d}")
				partSize = min(size - offset, CHUNK)
				phaseStart = done
				phase = "Writing"
				report()
				with open(path, "xb") as target:
					value = copyBytes(source, target, partSize, advance)
					phase = "Flushing"
					report()
					target.flush()
					fsync(target.fileno())
				phase = "Verifying"
				phaseStart = done
				report()
				if digest(path, advance=advance) != value:
					raise OSError("Backup read-back verification failed.")
				hashes.append(value)
		parts[name] = hashes
	with open(join(work, "backup.json"), "x", encoding="ascii") as target:
		dump({**(metadata or {}), "format": 1, "cid": cid, "parts": parts, "sizes": sizes}, target)
		target.flush()
		fsync(target.fileno())
	rename(work, final)
	progress("Backup written and verified   100%")
	return basename(final)


def backupSources(directory, cid, sizes=None):
	if sizes is None:
		sizes = blockSizes()
	# The earlier Windows backup consists of three raw files plus the measured CID.
	if not exists(join(directory, "backup.json")):
		identity = textFile(plain(join(directory, "emmc-identitaet-vor-externem-start.txt"))).splitlines()
		if f"/sys/block/mmcblk0/device/cid {cid}" not in identity:
			raise ValueError("The PC backup belongs to a different eMMC.")
		listing = textFile(plain(join(directory, "SHA256SUMS.txt"))).splitlines()
		hashes = {name: value for value, name in (line.split() for line in listing)}
		if len(listing) != len(sizes) or set(hashes) != {f"{x}.img" for x in sizes}:
			raise ValueError("Invalid checksum list.")
		return {name: [(join(directory, f"{name}.img"), size, hashes[f"{name}.img"])] for name, size in sizes.items()}
	with open(plain(join(directory, "backup.json")), encoding="ascii") as source:
		manifest = load(source)
	if manifest.get("cid") != cid or manifest.get("format") != 1 or set(manifest["parts"]) != set(sizes) or manifest.get("sizes", sizes) != sizes:
		raise ValueError("This backup belongs to a different eMMC or has an invalid manifest.")
	files = {}
	for name, size in sizes.items():
		hashes = manifest["parts"][name]
		if len(hashes) != (size + CHUNK - 1) // CHUNK:
			raise ValueError("Incomplete backup.")
		files[name] = [(join(directory, f"{name}.{i:03d}"), min(CHUNK, size - i * CHUNK), value) for i, value in enumerate(hashes)]
	return files


def verifyBackup(directory, progress, bootAreas=None):
	files = backupSources(directory, targetBoard())
	if bootAreas is not None:
		if bootAreas not in ((BOOT_AREAS[0],), (BOOT_AREAS[1],), BOOT_AREAS):
			raise ValueError("Select boot0, boot1 or both hardware boot areas.")
		files = {name: files[name] for name in bootAreas}
	verifyBackupFiles(files, progress)
	return files


def verifyBackupFiles(files, progress):
	for segments in files.values():
		for path, length, value in segments:
			with open(plain(path), "rb") as source:
				if source.seek(0, 2) != length:
					raise ValueError("Incorrect backup segment size.")
			progress(f"Checking {basename(path)}")
			if digest(path) != value:
				raise ValueError("Backup verification failed.")


def compareBootAreas(directory, progress):
	files = verifyBackup(directory, progress, BOOT_AREAS)
	mainState = "factory loader found" if hasFactoryLoader(join("/dev", "mmcblk0")) else "factory loader unconfirmed"
	result = [f"Main area: {mainState}"]
	for name, segments in files.items():
		progress(f"Reading {name}")
		state = "matches the backup" if digest(join("/dev", name)) == segments[0][2] else "differs from the backup"
		result.append(f"{name}: {state}")
	return "\n".join(result)


def hasFactoryLoader(path):
	try:
		with open(path, "rb") as source:
			source.seek(512)
			return sha256(source.read(FACTORY_LOADER_SIZE)).hexdigest() == FACTORY_LOADER_SHA256
	except OSError:
		return False


def restoreBackup(directory, progress, bootAreas=None):
	files = verifyBackup(directory, progress, bootAreas)
	if bootAreas is not None:
		if any(not hasFactoryLoader(files[name][0][0]) for name in bootAreas):
			raise ValueError("The selected backup does not contain the recognised GTX factory bootloader.")
	devices = {name: join("/dev", name) for name in ("mmcblk0", *BOOT_AREAS)}
	restoreVerifiedDevices(files, devices, "mmcblk0", progress, hasFactoryLoader if bootAreas else None)


def restoreVerifiedDevices(files, devices, mainArea, progress, loaderCheck=None):
	for name, segments in files.items():
		device = devices[name]
		force = join("/sys/class/block", basename(device), "force_ro") if name != mainArea else None
		if force and digest(device) == segments[0][2]:
			progress(f"{name} already matches the backup")
			continue
		if loaderCheck and not any(loaderCheck(path) for other, path in devices.items() if other != name):
			raise ValueError("Could not verify a second intact factory bootloader.")
		previous = textFile(force) if force else None
		try:
			if force:
				with open(force, "w") as flag:
					flag.write("0")
			with open(device, "r+b", buffering=0) as target:
				for path, length, expected in segments:
					start = target.tell()
					progress(f"Writing {basename(path)}")
					with open(plain(path), "rb") as source:
						if copyBytes(source, target, length) != expected:
							raise OSError("USB source data changed during the operation.")
					fsync(target.fileno())
					if posix_fadvise:
						posix_fadvise(target.fileno(), start, length, POSIX_FADV_DONTNEED)
					target.seek(start)
					check = sha256()
					for offset in range(0, length, BUFFER):
						check.update(target.read(min(BUFFER, length - offset)))
					if check.hexdigest() != expected:
						raise OSError("Internal eMMC read-back verification failed.")
		finally:
			if force:
				with open(force, "w") as flag:
					flag.write(previous)


def envDevice():
	part = "/sys/class/block/mmcblk0p3"
	if exists(join(part, "start")) and textFile(join(part, "start")) == "1286144" and textFile(join(part, "size")) == "16384" and usbProperty("mmcblk0p1", "LABEL") == "GTXSTARTUP":
		return "/dev/mmcblk0p3"
	return ENV


def currentEnv():
	with open(envDevice(), "rb") as source:
		raw = source.read(ENV_SIZE)
	values = decodeEnv(raw)
	return raw, b"gtx_usb" in values, b"gtx_atv" in values


def bootFlags(settings):
	command = bootCommand(settings)
	usb = b"gtx_usb" in settings and b"run gtx_usb" in command
	menu = settings[b"gtx_emmc"] == EMMC_BOOT if b"gtx_emmc" in settings else command.startswith(MENU_PREFIX)
	return usb, menu


def internalEnigma2(settings):
	if b"gtx_emmc" in settings or bootCommand(settings).endswith(b"run gtx_atv"):
		return True
	for device, name in (("mmcblk0p9", "linuxkernel"), ("mmcblk0p10", "rootfs")):
		try:
			if f"PARTNAME={name}" in textFile(join("/sys/class/block", device, "uevent")).splitlines():
				return True
		except FileNotFoundError:
			continue
	return False


def checkBootMedium(medium):
	# The stock boot command reads the first FAT partition of a USB disk.
	with open("/proc/self/mountinfo", encoding="utf-8") as source:
		mount = next((line.split(" - ", 1)[1].split() for line in source if line.split()[4] == medium), [])
	if len(mount) < 2 or mount[0] != "vfat" or not fullmatch(r"/dev/sd[a-z]+[13]", mount[1]):
		raise ValueError("Connect the GTX recovery drive or an Enigma2 drive with ORM.")
	if mount[1].endswith("3") and (usbProperty(basename(mount[1]), "LABEL") != "GTXORM" or not isfile(join(medium, "gtx/orm-slot"))):
		raise ValueError("The third partition does not contain GTX ORM.")
	directory = join(medium, "gtx")
	if digest(plain(join(directory, "gtx.dtb"))) != textFile("/etc/gtx-dtb.sha256"):
		raise ValueError("The USB device tree does not match this recovery.")
	with open(plain(join(directory, "recovery.img")), "rb") as source:
		header = source.read(2048)
		if len(header) != 2048 or header[:8] != b"ANDROID!":
			raise ValueError("Invalid USB boot image.")
		kernelSize, _, ramSize, _, secondSize, _, _, page, version = unpack_from("<9I", header, 8)
		if page != 2048 or version or secondSize or not (0 < kernelSize <= 32 * 1024 ** 2 and 0 < ramSize <= 32 * 1024 ** 2):
			raise ValueError("Unsupported USB boot image format.")
		kernel = source.read(kernelSize)
		source.seek(2048 + (kernelSize + 2047) // 2048 * 2048)
		ramdisk = source.read(ramSize)
		check = sha1()
		for part in (kernel, ramdisk, b""):
			check.update(part)
			check.update(pack("<I", len(part)))
		if len(ramdisk) != ramSize or check.digest() != header[576:596] or sha256(kernel).hexdigest() != textFile("/etc/gtx-kernel.sha256"):
			raise ValueError("USB boot image checksum mismatch.")


def usbProperty(name, key):
	result = run(["/sbin/blkid", "-p", "-s", key, "-o", "value", join("/dev", name)], capture_output=True, text=True)
	return result.stdout.strip() if result.returncode == 0 else ""


def systemDiskInfo(first):
	second = first[:-1] + "2"
	if (usbProperty(first, "LABEL"), usbProperty(first, "TYPE"), usbProperty(second, "LABEL"), usbProperty(second, "TYPE")) != ("GTXBOOT", "vfat", "GTX_OPENATV_USB", "ext4"):
		return None
	uuid = usbProperty(second, "UUID")
	if not fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", uuid):
		return None
	with usbMount(first) as medium:
		if exists(join(medium, "gtx/openatv-root.ext4.gz")) or exists(join(medium, "gtx/recovery.img")):
			return None
		marker = join(medium, "gtx/raw-kernel-v1")
		if exists(marker):
			kernel = first[:-1] + "4"
			if textFile(plain(marker)) != "GTX raw kernel v1" or textFile(join("/sys/class/block", kernel, "start")) != "919552" or textFile(join("/sys/class/block", kernel, "size")) != "131072" or textFile(join("/sys/class/block", second, "start")) != "1050624":
				return None
			with open(join("/dev", kernel), "rb") as source:
				header = source.read(2048)
				if header[:8] != b"ANDROID!" or b"gtx.slotinit=1" not in header[64:576].split(b"\0", 1)[0].split():
					return None
			return uuid, False, join("/dev", kernel)
		with open(plain(join(medium, "gtx/boot.img")), "rb") as source:
			header = source.read(2048)
		with open(plain(join(medium, "gtx/gtx.dtb")), "rb") as source:
			if header[:8] != b"ANDROID!" or source.read(4) != b"\xd0\x0d\xfe\xed":
				return None
	with usbMount(second) as medium:
		if isfile(join(medium, "usr/bin/enigma2")) and isfile(join(medium, "sbin/init.sysvinit")):
			return uuid, True, None
		if b"gtx.slotinit=1" in header[64:576].split(b"\0", 1)[0].split() and isdir(join(medium, "linuxrootfs1")) and not islink(join(medium, "linuxrootfs1")) and isfile(join(medium, "linuxrootfs1/usr/bin/enigma2")):
			return uuid, False, None
	return None


def installSlotFiles(medium, uuid, flat, assets, kernel=None):
	# Slots already selected by Enigma2 belong to the user. Seed only missing records.
	legacy = f"root=UUID={uuid} gtx.flat=1 rootfstype=ext4 rw rootwait\n".encode()
	record = f"root=UUID={uuid} {'gtx.flat=1 flash=1' if flat else 'rootsubdir=linuxrootfs1'} kernel=/dev/bootkernel rootfstype=ext4 rw rootwait\n".encode()
	if kernel:
		record = f"root=UUID={uuid} rootsubdir=linuxrootfs1 kernel={kernel} kernelpolicy=slot1 rootfstype=ext4 rw rootwait\n".encode()
	previous = record.replace(b"kernel=/dev/bootkernel", b"kernel=/gtx/boot.img")
	android = b"bootcmd=run storeboot gtx.android=1\n"
	migrations = {}
	first = join(medium, "STARTUP_1")
	if exists(first):
		with open(plain(first), "rb") as source:
			old = source.read(4097)
		if old == previous or (flat and old == legacy):
			migrations["STARTUP_1"] = record
		else:
			record = old
		if not 0 < len(record) <= 4096 or (flat and (b"gtx.flat=1" not in record.split() or f"root=UUID={uuid}".encode() not in record.split())):
			raise ValueError("Existing Slot 1 uses a different boot layout.")
	files = [(join("gtx", name), data) for name, data in assets.items()]
	for name, data in (("STARTUP_ANDROID", android), ("STARTUP", record)):
		if exists(join(medium, name)):
			with open(plain(join(medium, name)), "rb") as source:
				old = source.read(4097)
			if old == b"gtx.android=1\n":
				migrations[name] = android
			elif name == "STARTUP" and (old == previous or (flat and old == legacy)):
				migrations[name] = record
	files.extend((name, data) for name, data in (("STARTUP_1", record), ("STARTUP_ANDROID", android), ("STARTUP", record)) if not exists(join(medium, name)))
	files.extend(migrations.items())
	for name, data in files:
		path = join(medium, name)
		if exists(path) and digest(plain(path)) == sha256(data).hexdigest():
			continue
		with NamedTemporaryFile(dir=dirname(path), delete=False) as target:
			try:
				target.write(data)
				target.flush()
				fsync(target.fileno())
			except BaseException:
				unlink(target.name)
				raise
		try:
			if digest(target.name) != sha256(data).hexdigest():
				raise OSError(f"Read-back failed for {name}.")
			replace(target.name, path)
		finally:
			if exists(target.name):
				unlink(target.name)


def prepareSystemMenu(recoveryPart, assets):
	parts = usbPartitions()
	candidates = []
	for first in parts:
		if fullmatch(r"sd[a-z]+1", first) and (recoveryPart.endswith("3") or first[:-1] != recoveryPart[:-1]) and first[:-1] + "2" in parts:
			info = systemDiskInfo(first)
			if info:
				candidates.append((first, info))
	if len(candidates) != 1:
		raise ValueError("Connect exactly one GTX Enigma2 system drive to the second USB port.")
	first, info = candidates[0]
	if systemDiskInfo(first) != info:
		raise ValueError("The Enigma2 system drive changed.")
	with usbMount(first, writable=True) as medium:
		if usbProperty(first, "LABEL") != "GTXBOOT" or usbProperty(first[:-1] + "2", "UUID") != info[0] or exists(join(medium, "gtx/recovery.img")):
			raise ValueError("The Enigma2 boot partition changed.")
		installSlotFiles(medium, info[0], info[1], assets, kernel=info[2])
	return first


def readMenuAssets(recovery):
	assets = {}
	for name in ("bootmenu.bin", "bootmenu.scr"):
		with open(plain(join(recovery, "gtx/menu-assets", name)), "rb") as source:
			data = source.read(1048577)
		if not 0 < len(data) <= 1048576 or sha256(data).hexdigest() != textFile(join("/etc", name + ".sha256")):
			raise ValueError("The boot menu package does not match this recovery.")
		assets[name] = data
	return assets


def consumeOrmRequest(root):
	if not fullmatch(r"UUID=[0-9a-fA-F-]{36}", root):
		return
	parts = usbPartitions()
	firsts = [part for part in parts if fullmatch("sd[a-z]+1", part) and part[:-1] + "3" in parts and usbProperty(part, "LABEL") == "GTXBOOT" and usbProperty(part[:-1] + "2", "UUID") == root[5:] and usbProperty(part[:-1] + "3", "LABEL") == "GTXORM"]
	internal = usbProperty("mmcblk0p10", "UUID") == root[5:] and usbProperty("mmcblk0p10", "LABEL") == "GTXDATA" and usbProperty("mmcblk0p1", "LABEL") == "GTXSTARTUP" and usbProperty("mmcblk0p8", "LABEL") == "GTXORM"
	if internal:
		targetBoard()
		if not firsts and textFile("/sys/class/block/mmcblk0p1/start") == "8192" and textFile("/sys/class/block/mmcblk0p1/size") == "65536":
			medium = "/mnt/gtx-startup"
			makedirs(medium, exist_ok=True)
			run(["/bin/busybox", "mount", "-t", "vfat", "-o", "rw,nodev,nosuid,noexec", "/dev/mmcblk0p1", medium], check=True)
			try:
				removeOrmRequest(medium, root)
			finally:
				run(["/bin/busybox", "umount", medium], check=True)
			return
		raise ValueError("Cannot uniquely identify the internal startup partition.")
	if len(firsts) != 1:
		raise ValueError("Cannot identify the Enigma2 drive for the one-time ORM request.")
	with usbMount(firsts[0], writable=True) as medium:
		removeOrmRequest(medium, root)


def removeOrmRequest(medium, root):
	request = join(medium, "STARTUP_ONCE")
	if exists(request):
		with open(plain(request), "rb") as once, open(plain(join(medium, "STARTUP_RECOVERY")), "rb") as recovery:
			data = recovery.read(4097)
			if 0 < len(data) <= 4096 and once.read(4097) == data and f"gtx.system={root}".encode() in data.split():
				unlink(request)


def changeBoot(medium, usb, atv, menu=None):
	device = envDevice()
	cid = targetBoard(factoryLayout=device == ENV)
	if usb or menu is not None:
		checkBootMedium(medium)
	raw, _, _ = currentEnv()
	settings = decodeEnv(raw)
	wasUsb, wasMenu = bootFlags(settings)
	if ((wasUsb and not usb) or (wasMenu and menu is False)) and internalEnigma2(settings):
		raise ValueError(BOOT_LOCK_REASON)
	updated = makeEnv(raw, usb, atv, menu)
	if updated == raw:
		return
	path = join(medium, f"gtx-env-{cid}-{sha256(raw).hexdigest()[:16]}.bin")
	if not exists(path):
		with open(path, "xb") as target:
			target.write(raw)
			target.flush()
			fsync(target.fileno())
	if digest(plain(path)) != sha256(raw).hexdigest():
		raise ValueError("The U-Boot environment backup failed verification.")
	commitEnv(device, raw, updated)


def installAtv(medium, progress):
	# Retain the recovery entry point, but never fall back to the former Android
	# system/boot writer when the requested operation is a complete GPT install.
	raise ValueError("Internal Enigma2 installation is not released: the complete offline package and the eMMC boot-area fallback must be verified first. Android has not been changed.")
