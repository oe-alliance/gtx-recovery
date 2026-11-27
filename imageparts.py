from gzip import compress, decompress
from hashlib import file_digest
from json import dump
from mmap import ACCESS_READ, mmap
from os.path import getsize, join
from stat import S_IFREG
from struct import pack
from sys import argv
from bootenv import EMMC_BOOT, USB_BOOT
from bootimage import bootImage
from emmcinstall import imageDigest, imageExtents, partitionTables
from ramdisk import archive
from rawkernel import RawKernel


def readFile(path):
	with open(path, "rb") as source:
		return source.read()


def checksum(path):
	with open(path, "rb") as source:
		return file_digest(source, "sha256").hexdigest()


def kernelImage(image, tree, slot):
	kernel = readFile(image)
	if kernel[56:60] != b"ARM\x64":
		raise ValueError("Expected the deployed ARM64 Image")
	with open("kernel.gz", "wb") as target:
		target.write(compress(kernel, compresslevel=9, mtime=0))
	boot = bootImage(readFile("kernel.gz"), readFile(slot), b"fbcon=map:9 gtx.slotinit=1 kernelpolicy=slot1")
	with open("kernel.bin", "wb") as target:
		target.write(RawKernel.buildImage(boot, readFile(tree)))


def recoveryImage(base, directory, plan):
	kernel = readFile("kernel.gz")
	extras = {}
	for name, path in (("gtx-kernel", "kernel.gz"), ("gtx-dtb", join(directory, "gtx.dtb")), ("bootmenu.bin", join(directory, "menu-assets", "bootmenu.bin")), ("bootmenu.scr", join(directory, "menu-assets", "bootmenu.scr"))):
		extras[join("etc", f"{name}.sha256")] = (S_IFREG | 0o444, checksum(path).encode())
	if plan:
		extras["etc/gtx-emmc-install.json"] = (S_IFREG | 0o444, readFile(plan))
		extras["etc/gtx-usb-system-image"] = (S_IFREG | 0o444, b"")
	# The kernel unpacks successive four-byte-aligned newc archives in order.
	ram = compress(decompress(readFile(base)) + archive(extras), compresslevel=9, mtime=0)
	image = bootImage(kernel, ram, b"fbcon=map:9")
	# The smallest released ORM filesystem is the 36 MiB third USB partition.
	if len(image) > 32 * 1024 ** 2:
		raise ValueError("ORM leaves insufficient space for the GTX USB recovery assets")
	with open(join(directory, "recovery.img"), "wb") as target:
		target.write(image)


def installPlan(disk, install, output):
	plan = {"size": getsize(disk), "sha256": checksum(disk), "parts": {}}
	parts = {"bootoptions": "startup.fat", "logo": "board/logo.img", "recovery": "internal-orm.fat", "linuxkernel": "kernel.bin", "rootfs": "internal.ext4"}
	with open(disk, "rb") as source:
		for name, start, count in imageExtents(plan):
			path = parts[name]
			if getsize(path) != count * 512:
				raise ValueError(f"{name} has the wrong partition size")
			digest = imageDigest(source, start * 512, count * 512)
			if digest != checksum(path):
				raise ValueError(f"The {name} partition does not match the installation payload")
			plan["parts"][name] = digest
	plan["head"] = readFile(join(install, "gpt-head.bin")).hex()
	plan["tail"] = readFile(join(install, "gpt-tail.bin")).hex()
	plan["env"] = readFile(join(install, "env.txt")).decode("ascii")
	partitionTables(plan, plan["size"])
	with open(output, "w", encoding="ascii") as target:
		dump(plan, target, separators=(",", ":"))


def markInstaller(disk, payload):
	size = getsize(payload)
	with open(disk, "r+b") as target, open(payload, "rb") as source:
		with mmap(target.fileno(), 413 * 1024 ** 2, access=ACCESS_READ) as fat:
			start = fat.find(source.read(4096), 1024 ** 2)
		if start < 1024 ** 2 or start + size > 413 * 1024 ** 2:
			raise ValueError("The offline installer exceeds the GTX boot partition")
		target.seek(start)
		source.seek(0)
		while data := source.read(1024 ** 2):
			if data != target.read(len(data)):
				raise ValueError("The offline installer must be contiguous on FAT")
		target.seek(0)
		target.write(pack("<8sQQ", b"GTXDUAL1", start, size))


if __name__ == "__main__":
	if argv[1] == "env":
		with open(argv[2], "wb") as target:
			target.write(b"gtx_usb=" + USB_BOOT + b"\ngtx_emmc=" + EMMC_BOOT + b"\nbootcmd=run gtx_usb;run gtx_emmc\n")
	elif argv[1] == "kernel":
		kernelImage(*argv[2:])
	elif argv[1] == "orm":
		recoveryImage(argv[2], argv[3], argv[4] if len(argv) == 5 else None)
	elif argv[1] == "plan":
		installPlan(*argv[2:])
	elif argv[1] == "marker":
		markInstaller(*argv[2:])
	else:
		raise SystemExit("Expected kernel, orm, env, plan or marker")
