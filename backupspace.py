from fcntl import ioctl
from os import fsync
from os.path import dirname, exists, join, realpath
from re import fullmatch
from struct import pack_into, unpack_from
from subprocess import run
from time import sleep
from storage import checkBootMedium, targetBoard, textFile, usbMount, usbPartitions


DISK_ID = 0x58545247
BOOT_START = 2048
BOOT_SECTORS = 655360
RECOVERY_SIZES = (BOOT_SECTORS, 1048576)


def dataEntry(sector, total):
	if len(sector) != 512 or sector[510:] != b"\x55\xaa" or unpack_from("<I", sector, 440)[0] != DISK_ID:
		raise ValueError("Select the first partition of a GTX Recovery Rufus drive.")
	bootStart, bootSectors = unpack_from("<II", sector, 454)
	if sector[446] != 128 or sector[450] != 12 or bootStart != BOOT_START or bootSectors not in RECOVERY_SIZES:
		raise ValueError("The boot partition differs from the recovery image.")
	if any(sector[462:510]):
		raise ValueError("Another partition already exists. Select it under Back up eMMC.")
	start = BOOT_START + bootSectors
	length = min(total, 0x100000000) - start
	if length * 512 < 32_000_000_000:
		raise ValueError("At least 32 GB of unused space is required after the boot partition.")
	entry = bytearray(16)
	entry[1:4] = entry[5:8] = b"\xfe\xff\xff"
	entry[4] = 12
	pack_into("<II", entry, 8, start, length)
	return bytes(entry)


def autoPrepareSpace(progress, waitForUsb=False):
	if waitForUsb and not usbPartitions():
		progress("Looking for the recovery USB drive...")
		for attempt in range(40):
			sleep(0.25)
			if usbPartitions():
				break
	candidates = []
	for part in usbPartitions():
		if not fullmatch("sd[a-z]+1", part):
			continue
		disk = part[:-1]
		root = join("/sys/class/block", disk)
		if exists(join(root, disk + "2")) or int(textFile(join(root, part, "size"))) not in RECOVERY_SIZES or int(textFile(join(root, part, "start"))) != BOOT_START:
			continue
		with open(join("/dev", disk), "rb") as source:
			sector = source.read(512)
		try:
			dataEntry(sector, int(textFile(join(root, "size"))))
		except ValueError:
			continue
		candidates.append(part)
	if len(candidates) == 1:
		targetBoard()
		progress("Preparing backup storage in unused space on the recovery drive...")
		return prepareSpace(candidates[0])
	return None


def prepareSpace(part):
	if part not in usbPartitions() or not fullmatch("sd[a-z]+1", part):
		raise ValueError("Select a recovery boot partition.")
	with usbMount(part) as medium:
		checkBootMedium(medium)
	disk = part[:-1]
	root = join("/sys/class/block", disk)
	if dirname(realpath(join("/sys/class/block", part))) != realpath(root) or textFile(join(root, "queue/logical_block_size")) != "512":
		raise ValueError("Unsupported USB drive geometry.")
	with open("/proc/self/mountinfo") as mounts:
		if any(line.split(" - ", 1)[1].split()[1].startswith("/dev/" + disk) for line in mounts):
			raise ValueError("A partition of this USB drive is mounted.")
	with open(join("/dev", disk), "r+b", buffering=0) as target:
		sector = target.read(512)
		entry = dataEntry(sector, int(textFile(join(root, "size"))))
		if (int(textFile(join(root, part, "start"))), int(textFile(join(root, part, "size")))) != unpack_from("<II", sector, 454):
			raise ValueError("The live USB partition differs from its partition table.")
		target.seek(462)
		if target.write(entry) != len(entry):
			raise OSError("Could not create the backup partition.")
		fsync(target.fileno())
		target.seek(0)
		if target.read(512) != sector[:462] + entry + sector[478:]:
			raise OSError("USB partition table verification failed.")
		ioctl(target, 0x125f)  # BLKRRPART
	data = disk + "2"
	for attempt in range(50):
		if exists(join("/dev", data)) and data in usbPartitions():
			break
		sleep(0.1)
	if data not in usbPartitions() or dirname(realpath(join("/sys/class/block", data))) != realpath(root) or (int(textFile(join(root, data, "start"))), int(textFile(join(root, data, "size")))) != unpack_from("<II", entry, 8):
		raise OSError("The new partition was not detected.")
	run(["/sbin/mkfs.vfat", "-n", "GTXBACKUP", join("/dev", data)], check=True)
	with usbMount(data):
		pass
	return data
