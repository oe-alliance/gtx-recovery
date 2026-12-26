#!/usr/bin/python3
# Everything about gtx-uboot, the newer U-Boot that the factory boot loader
# starts: its place behind the 64 KiB environment at the end of the env
# partition, in the eMMC layouts of openATV and Android alike, and the boot
# command that starts it. gtx-recovery uses this module for the boot command;
# the gtx-uboot package installs it as gtx-uboot-install, which writes both
# (only from slot 1, as when flashing). A USB start keeps the eMMC read-only:
# the writes lift that lock and set it again afterwards.
#   gtx-uboot-install              write gtx-uboot and let the boot command start it
#   gtx-uboot-install --enable     the same
#   gtx-uboot-install --disable    restore the boot command, fill gtx-uboot with zeros
#   gtx-uboot-install --status     show what is there
from contextlib import contextmanager
from fcntl import ioctl
from os import fsync
from struct import pack, unpack_from
from sys import argv, exit
from zlib import crc32

ENV_SIZE = 65536
DISK = "/dev/mmcblk0"
ENV = 1286144 * 512
IMAGE = ENV + 0x5FF000
IMAGE_SIZE = 0x200004
SOURCE = "/usr/share/gtx-uboot/u-boot.img"
BLKROSET = 0x125D
# The factory boot loader starts gtx-uboot if its CRC32 matches. gtx-uboot
# starts from USB, or returns, and the factory boot loader starts the internal
# system without USB. Otherwise the factory boot loader runs gtx_bootcmd itself.
CHAIN_BOOT = b"store read env 0x01000000 0x5ff000 0x200004; if crc32 0x01000000 0x200000 0x00f00000 && cmp.l 0x00f00000 0x01200000 1; then go 0x01000000; run gtx_internal; fi; run gtx_bootcmd"
# Chain commands written by earlier versions, still recognised and replaced.
OLD_CHAIN_BOOTS = (b"store read env 0x01000000 0x5ff000 0x200004; if crc32 0x01000000 0x200000 0x00f00000 && cmp.l 0x00f00000 0x01200000 1; then go 0x01000000; fi; run gtx_bootcmd",)
CHAIN_BOOTS = (CHAIN_BOOT,) + OLD_CHAIN_BOOTS


def decodeEnv(raw):
	if len(raw) != ENV_SIZE or unpack_from("<I", raw)[0] != crc32(raw[4:]):
		raise ValueError("Unsupported U-Boot environment or invalid CRC.")
	body, end, padding = raw[4:].partition(b"\0\0")
	if not end or any(padding):
		raise ValueError("Unsupported U-Boot environment padding.")
	values = {}
	for item in body.split(b"\0"):
		key, sep, value = item.partition(b"=")
		if not sep or not key or key in values:
			raise ValueError("Invalid U-Boot environment entry.")
		values[key] = value
	return values


def encodeEnv(values):
	body = b"\0".join(key + b"=" + value for key, value in values.items()) + b"\0\0"
	if len(body) > ENV_SIZE - 4:
		raise ValueError("U-Boot environment is full.")
	body = body.ljust(ENV_SIZE - 4, b"\0")
	return pack("<I", crc32(body)) + body


def bootCommand(values):
	return values.get(b"gtx_bootcmd", b"") if values.get(b"bootcmd") in CHAIN_BOOTS else values.get(b"bootcmd", b"")


def unchainEnv(values):
	"""The boot command without the start of gtx-uboot."""
	if values.get(b"bootcmd") in CHAIN_BOOTS:
		if b"gtx_bootcmd" not in values:
			raise ValueError("The boot command starts gtx-uboot without gtx_bootcmd.")
		values[b"bootcmd"] = values.pop(b"gtx_bootcmd")
		values.pop(b"gtx_internal", None)
	elif b"gtx_bootcmd" in values:
		raise ValueError("Conflicting GTX boot variables found.")
	return values


def chainEnv(values):
	"""A boot command of gtx-recovery starts gtx-uboot first; the plain factory start stays."""
	unchainEnv(values)
	bootcmd = values.get(b"bootcmd", b"")
	if b"run gtx_" in bootcmd:
		values[b"gtx_bootcmd"] = bootcmd
		values[b"gtx_internal"] = bootcmd.rpartition(b";")[2]
		values[b"bootcmd"] = CHAIN_BOOT
	return values


def readAt(disk, offset, size):
	disk.seek(offset)
	return disk.read(size)


@contextmanager
def writable():
	with open("/sys/block/mmcblk0/ro") as flag:
		readOnly = flag.read().strip() != "0"
	with open(DISK, "rb") as lock:
		if readOnly:
			ioctl(lock, BLKROSET, pack("i", 0))
		try:
			yield
		finally:
			if readOnly:
				ioctl(lock, BLKROSET, pack("i", 1))


def writeAt(offset, data, what):
	with open(DISK, "r+b", buffering=0) as disk:
		disk.seek(offset)
		disk.write(data)
		fsync(disk.fileno())
		if readAt(disk, offset, len(data)) != data:
			exit(f"Read-back of {what} failed.")


def status():
	with open(DISK, "rb") as disk:
		raw = readAt(disk, ENV, ENV_SIZE)
		current = readAt(disk, IMAGE, IMAGE_SIZE)
	try:
		values = decodeEnv(raw)
	except ValueError:
		print(f"No U-Boot environment found on {DISK}.")
		return
	print(f"Boot command starts gtx-uboot: {'yes' if values.get(b'bootcmd') == CHAIN_BOOT else 'no'}")
	with open(SOURCE, "rb") as source:
		image = source.read()
	if current == image:
		print("gtx-uboot: enabled, current version")
	elif not any(current):
		print("gtx-uboot: disabled")
	elif crc32(current[:-4]).to_bytes(4, "big") == current[-4:]:
		print("gtx-uboot: enabled, other version than this package")
	else:
		print("gtx-uboot: invalid, the factory boot loader skips it")


def main():
	if argv[1:] not in ([], ["--enable"], ["--disable"], ["--status"]):
		exit("Usage: gtx-uboot-install [--enable | --disable | --status]")
	if argv[1:] == ["--status"]:
		status()
		return
	disable = argv[1:] == ["--disable"]
	with open("/proc/cmdline") as fd:
		if "rootsubdir=linuxrootfs1" not in fd.read().split():
			print("All slots share the gtx-uboot of slot 1, it is changed there.")
			return
	if disable:
		image = bytes(IMAGE_SIZE)
	else:
		with open(SOURCE, "rb") as source:
			image = source.read()
	with open(DISK, "rb") as disk:
		raw = readAt(disk, ENV, ENV_SIZE)
		current = readAt(disk, IMAGE, len(image))
	try:
		values = decodeEnv(raw)
		newValues = unchainEnv(dict(values)) if disable else chainEnv(dict(values))
		newRaw = encodeEnv(newValues)
	except ValueError as error:
		exit(f"{error} Nothing written.")
	if current == image and newValues == values:
		return
	with writable():
		# The boot command never points at a missing gtx-uboot: write it first, remove it last.
		if not disable and current != image:
			writeAt(IMAGE, image, "gtx-uboot")
			print("gtx-uboot written to the env partition.")
		if newValues != values:
			writeAt(ENV, newRaw, "the U-Boot environment")
			print("Boot command restored." if disable else "Boot command starts gtx-uboot.")
		if disable and current != image:
			writeAt(IMAGE, image, "gtx-uboot")
			print("gtx-uboot removed from the env partition.")


if __name__ == "__main__":
	main()
