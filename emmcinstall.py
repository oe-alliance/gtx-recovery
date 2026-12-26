from contextlib import nullcontext
from glob import glob
from hashlib import sha256
from json import dumps, load
from os import fsync, makedirs, rename, unlink
from os.path import basename, exists, getsize, join, realpath
from re import fullmatch
from shutil import disk_usage
from struct import pack_into, unpack_from
from tempfile import NamedTemporaryFile
from zlib import crc32
from bootenv import EMMC_BOOT, ENV_SIZE, USB_BOOT, decodeEnv, encodeEnv, makeEnv
from gtxuboot import chainEnv, unchainEnv
from rescueimage import openInstallSource
from storage import BOOT_AREAS, BUFFER, checkBootMedium, copyBytes, digest, hasFactoryLoader, plain, posix_fadvise, targetBoard, textFile, usbMount, usbPartitions, usbProperty

if posix_fadvise:
	from os import POSIX_FADV_DONTNEED  # Unavailable on the Windows build host.


EMMC_PLAN = "/etc/gtx-emmc-install.json"
TARGET = "/dev/mmcblk0"
ENV_OFFSET = 1286144 * 512
ROOT_SECTOR = 2293760
FIXED_EXTENTS = (("linuxkernel", 2162688, 131072), ("recovery", 1966080, 131072), ("logo", 1318912, 16384), ("bootoptions", 8192, 65536))
# Sector ranges from the C21 factory map. rsv remains in a gap of the new GPT.
FACTORY_REGIONS = (("reserved", 73728, 131072), ("env", 1286144, 16384), ("cri_data", 1482752, 16384), ("param", 1515520, 32768), ("rsv", 1613824, 32768), ("tee", 1732608, 65536))


def imageDigest(source, start, size, target=None, progress=None):
	source.seek(start)
	if target is not None:
		target.seek(start)
	check = sha256()
	done = 0
	while done < size:
		data = source.read(min(BUFFER, size - done))
		if not data:
			raise OSError("Unexpected end of image or device.")
		if target is not None and target.write(data) != len(data):
			raise OSError("Incomplete eMMC write.")
		check.update(data)
		done += len(data)
		if progress:
			progress(done * 100 // size)
	return check.hexdigest()


def installEnvironment(before, overlay):
	updates = dict(x.split(b"=", 1) for x in overlay.encode("ascii").splitlines())
	if updates != {b"gtx_emmc": EMMC_BOOT, b"gtx_usb": USB_BOOT, b"bootcmd": b"run gtx_usb;run gtx_emmc"}:
		raise ValueError("Invalid GTX boot environment template.")
	values = decodeEnv(before)
	plain = unchainEnv(dict(values))
	if all(plain.get(key) == value for key, value in updates.items()) and chainEnv(plain) == values:
		return before
	values = unchainEnv(decodeEnv(makeEnv(before, True, False, menu=False)))
	if values.get(b"loadaddr") != b"1080000":
		raise ValueError("Unexpected internal boot configuration.")
	values.update(updates)
	return encodeEnv(chainEnv(values))


def checkReceiver(plan):
	cid = targetBoard()
	for area in BOOT_AREAS:
		if not hasFactoryLoader(join("/dev", area)):
			raise ValueError(f"The C21 loader in {area} does not match. Installation stopped.")
	with open(TARGET, "rb") as disk:
		if textFile("/sys/class/block/mmcblk0/queue/logical_block_size") != "512":
			raise ValueError("The GTX partition layout requires 512-byte logical sectors.")
		size = disk.seek(0, 2)
		head, tail = partitionTables(plan, size)
		disk.seek(0)
		if disk.read(len(head)) != head:
			disk.seek(size - len(tail))
			if disk.read(len(tail)) != tail:
				targetBoard(factoryLayout=True)
				for name, sector, sectors in FACTORY_REGIONS:
					base = join("/sys/class/block/mmcblk0", name)
					if int(textFile(join(base, "start"))) != sector or int(textFile(join(base, "size"))) != sectors:
						raise ValueError(f"Unexpected factory partition geometry for {name}.")
				if not hasFactoryLoader(TARGET):
					raise ValueError("The factory main-area loader could not be verified.")
		disk.seek(ENV_OFFSET)
		env = disk.read(ENV_SIZE)
	return cid, env, installEnvironment(env, plan["env"])


def imageExtents(plan):
	rootBytes = plan["size"] - (ROOT_SECTOR + 2048) * 512
	if rootBytes not in (800 * 1024 ** 2, 1536 * 1024 ** 2):
		raise ValueError("Unsupported GTX eMMC root filesystem size.")
	return (("rootfs", ROOT_SECTOR, rootBytes // 512), *FIXED_EXTENTS)


def partitionTables(plan, diskBytes):
	head, tail = bytearray.fromhex(plan["head"]), bytearray.fromhex(plan["tail"])
	if len(head) != 34 * 512 or len(tail) != 33 * 512 or head[450] != 0xEE or head[510:512] != b"\x55\xaa" or head[1024:] != tail[:-512]:
		raise ValueError("Invalid GTX partition tables in recovery.")
	last = unpack_from("<Q", head, 512 + 32)[0]
	for header, current, other, entries in ((head[512:1024], 1, last, 2), (tail[-512:], last, 1, last - 32)):
		if header[:8] != b"EFI PART" or unpack_from("<II", header, 8) != (65536, 92) or unpack_from("<QQ", header, 24) != (current, other) or unpack_from("<Q", header, 48)[0] != last - 33 or unpack_from("<QIII", header, 72) != (entries, 128, 128, crc32(head[1024:])) or crc32(header[:16] + bytes(4) + header[20:92]) != unpack_from("<I", header, 16)[0]:
			raise ValueError("Invalid GTX partition table checksum or geometry.")
	# Partition 10 is the last used entry. Only its end and GPT disk-end fields move.
	rootEntry = 1024 + 9 * 128
	if head[rootEntry + 56:rootEntry + 128].decode("utf-16le").rstrip("\0") != "rootfs" or unpack_from("<QQ", head, rootEntry + 32) != (ROOT_SECTOR, last - 33) or any(head[rootEntry + 128:]):
		raise ValueError("Invalid GTX root partition in recovery.")
	targetLast = diskBytes // 512 - 1
	if diskBytes % 512 or targetLast - 33 < ROOT_SECTOR + imageExtents(plan)[0][2] - 1:
		raise ValueError("The internal eMMC has insufficient space for this image.")
	pack_into("<I", head, 458, min(targetLast, 0xFFFFFFFF))
	pack_into("<Q", head, rootEntry + 40, targetLast - 33)
	tail[:-512] = head[1024:]
	entriesCrc = crc32(head[1024:])
	for table, offset, current, other, entries in ((head, 512, 1, targetLast, 2), (tail, len(tail) - 512, targetLast, 1, targetLast - 32)):
		pack_into("<QQ", table, offset + 24, current, other)
		pack_into("<Q", table, offset + 48, targetLast - 33)
		pack_into("<Q", table, offset + 72, entries)
		pack_into("<I", table, offset + 88, entriesCrc)
		pack_into("<I", table, offset + 16, 0)
		pack_into("<I", table, offset + 16, crc32(table[offset:offset + 92]))
	return head, tail


def checkInstallImage(path, progress):
	with open(EMMC_PLAN, encoding="ascii") as source:
		plan = load(source)
	with openInstallSource(plain(path), plan["size"]) as image:
		check = imageDigest(image, 0, plan["size"], progress=lambda percent: progress(f"Checking eMMC image   {percent}%"))
	if check != plan["sha256"]:
		for name in glob("/etc/gtx-emmc-previous*.json"):
			with open(name, encoding="ascii") as source:
				previous = load(source)
			if previous.get("sha256") == check and previous.get("size") == plan["size"]:
				plan = previous
				break
		else:
			raise ValueError("Choose the matching GTX eMMC image for this recovery.")
	if set(plan["parts"]) != {name for name, _, _ in imageExtents(plan)} or not all(fullmatch("[0-9a-f]{64}", digest) for digest in (plan["sha256"], *plan["parts"].values())):
		raise ValueError("Invalid GTX eMMC installation manifest.")
	checkReceiver(plan)
	return plan


def writeInstallImage(image, disk, plan, before, after, progress, preserveLogo=False):
	sizeBytes = disk.seek(0, 2)
	head, tail = partitionTables(plan, sizeBytes)
	for name, sector, sectors in imageExtents(plan):
		if preserveLogo and name == "logo":
			continue
		start, size = sector * 512, sectors * 512
		expected = plan["parts"][name]
		if imageDigest(image, start, size, disk, lambda percent: progress(f"Writing {name}   {percent}%")) != expected:
			raise OSError(f"The image changed while writing {name}.")
		disk.flush()
		fsync(disk.fileno())
		if posix_fadvise:
			posix_fadvise(disk.fileno(), start, size, POSIX_FADV_DONTNEED)
		if imageDigest(disk, start, size, progress=lambda percent: progress(f"Checking {name}   {percent}%")) != expected:
			raise OSError(f"Read-back failed for {name}.")
	disk.seek(ENV_OFFSET)
	if disk.read(ENV_SIZE) != before:
		raise OSError("The boot environment changed during installation.")
	for label, start, data in (("backup GPT", sizeBytes - len(tail), tail), ("primary GPT", 0, head), ("boot environment", ENV_OFFSET, after)):
		progress(f"Writing {label}")
		disk.seek(start)
		if disk.write(data) != len(data):
			raise OSError(f"Incomplete write of {label}.")
		disk.flush()
		fsync(disk.fileno())
		disk.seek(start)
		if disk.read(len(data)) != data:
			raise OSError(f"Read-back failed for {label}.")


def saveFactoryData(medium, cid, env, progress, folder="GTX-Factory"):
	directory = join(medium, folder, cid)
	if realpath(directory) != directory:
		raise ValueError("Invalid factory backup directory on the recovery medium.")
	makedirs(directory, exist_ok=True)
	manifest = {"format": 1, "cid": cid, "regions": {}}
	serial = decodeEnv(env).get(b"serial#", b"")
	if fullmatch(rb"[A-Za-z0-9._-]{1,64}", serial):
		manifest["bootloaderSerial"] = serial.decode("ascii")
	with open(TARGET, "rb") as disk:
		for name, sector, sectors in FACTORY_REGIONS:
			progress(f"Backing up factory data   {name}")
			start, size = sector * 512, sectors * 512
			check = imageDigest(disk, start, size)
			filename = f"{name}-{check}.img"
			path = join(directory, filename)
			if not exists(path):
				if disk_usage(medium).free < size + 65536:
					raise ValueError("The recovery boot partition needs more free space for this receiver's factory backup. Keep existing backups.")
				target = NamedTemporaryFile(dir=directory, suffix=".partial", delete=False)
				try:
					with target:
						disk.seek(start)
						if copyBytes(disk, target, size) != check:
							raise OSError(f"Factory data changed while saving {name}.")
						target.flush()
						fsync(target.fileno())
					rename(target.name, path)
				finally:
					if exists(target.name):
						unlink(target.name)
			manifest["regions"][name] = {"startSector": sector, "sectors": sectors, "sha256": check}
	record = (dumps(manifest, sort_keys=True, indent=2) + "\n").encode("ascii")
	manifestName = f"snapshot-{sha256(record).hexdigest()}.json"
	path = join(directory, manifestName)
	if not exists(path):
		target = NamedTemporaryFile(dir=directory, suffix=".partial", delete=False)
		try:
			with target:
				target.write(record)
				target.flush()
				fsync(target.fileno())
			rename(target.name, path)
		finally:
			if exists(target.name):
				unlink(target.name)
	return manifestName, record


def verifyFactoryData(medium, cid, snapshot, before, after, progress, folder="GTX-Factory"):
	name, expected = snapshot
	directory = join(medium, folder, cid)
	with open(plain(join(directory, name)), "rb") as source:
		if source.read(len(expected) + 1) != expected:
			raise ValueError("The factory backup manifest differs from this receiver.")
		source.seek(0)
		manifest = load(source)
	if manifest["cid"] != cid or name != f"snapshot-{sha256(expected).hexdigest()}.json":
		raise ValueError("Invalid factory snapshot identifier.")
	regions = manifest["regions"]
	installed = {}
	for name, _, sectors in FACTORY_REGIONS:
		progress(f"Checking factory backup   {name}")
		check = regions[name]["sha256"]
		path = plain(join(directory, f"{name}-{check}.img"))
		if getsize(path) != sectors * 512 or digest(path) != check:
			raise ValueError(f"Factory backup verification failed for {name}.")
		installed[name] = check
		if name == "env":
			with open(path, "rb") as source:
				if source.read(ENV_SIZE) != before:
					raise ValueError("The boot settings differ from the factory snapshot.")
				value = sha256(after)
				while data := source.read(BUFFER):
					value.update(data)
				installed[name] = value.hexdigest()
	return installed


def installEmmcImage(part, filename, plan, progress, ramDirectory=None):
	if basename(filename) != filename:
		raise ValueError("Invalid eMMC image filename.")
	cid, before, after = checkReceiver(plan)
	partitions = usbPartitions()
	sticks = [x for x in partitions if fullmatch("sd[a-z]+1", x) and usbProperty(x, "LABEL") == "GTXRESCUE" and usbProperty(x, "TYPE") == "vfat"]
	useSystemDrive = not sticks
	if useSystemDrive:
		for boot in partitions:
			if not fullmatch("sd[a-z]+1", boot) or usbProperty(boot, "LABEL") != "GTXBOOT" or usbProperty(boot, "TYPE") != "vfat":
				continue
			orm = f"{boot[:-1]}3"
			if orm not in partitions or usbProperty(orm, "LABEL") != "GTXORM" or textFile(join("/sys/class/block", boot, "size")) not in ("819200", "843776"):
				continue
			with usbMount(boot) as medium:
				if not exists(join(medium, "gtx", "usb-system-menu")):
					continue
			with usbMount(orm) as medium:
				checkBootMedium(medium)
			sticks.append(boot)
	if len(sticks) != 1:
		raise ValueError("Connect one GTX recovery drive or one GTX USB system drive to save this receiver's factory data.")
	stick = sticks[0]
	with usbMount(stick, writable=True) as medium:
		if not useSystemDrive:
			checkBootMedium(medium)
		snapshot = saveFactoryData(medium, cid, before, progress)
	# Unmount and reopen the external FAT before trusting the saved bytes.
	with usbMount(stick) as medium:
		expected = verifyFactoryData(medium, cid, snapshot, before, after, progress)
	sourceMount = nullcontext(ramDirectory) if ramDirectory is not None else usbMount(part)
	with sourceMount as medium, openInstallSource(plain(join(medium, filename)), plan["size"]) as image:
		# Recheck the selected file after the confirmation dialog, before the first write.
		if imageDigest(image, 0, plan["size"], progress=lambda percent: progress(f"Checking source   {percent}%")) != plan["sha256"]:
			raise ValueError("The selected eMMC image has changed.")
		if checkReceiver(plan) != (cid, before, after):
			raise ValueError("The receiver or its boot settings changed before installation.")
		with open(TARGET, "r+b", buffering=0) as disk:
			writeInstallImage(image, disk, plan, before, after, progress)
			for name, sector, sectors in FACTORY_REGIONS:
				progress(f"Checking installed factory data   {name}")
				if imageDigest(disk, sector * 512, sectors * 512) != expected[name]:
					raise OSError(f"The installed factory data differs from the USB backup for {name}.")
