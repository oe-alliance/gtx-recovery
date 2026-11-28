from gzip import compress
from json import dump
from os.path import getsize, join
from sys import argv
from bootimage import bootImage
from emmcinstall import imageDigest, imageExtents, partitionTables
from imageparts import checksum, readFile
from ramdisk import Ramdisk, archive


class C20Images:
	@staticmethod
	def recovery(root, kernel, ramfs, output):
		disk = Ramdisk(root)
		disk.common(ethernetFirmware=False)
		disk.script("init", "full-usb-init.sh")
		disk.script("slot-modules.sh", "slot-modules.sh")
		with open(join(output, "gtcombo-slot.cpio.gz"), "wb") as target:
			target.write(compress(archive(disk.entries), mtime=0))
		data = bootImage(compress(readFile(kernel), mtime=0), readFile(ramfs), b"fbcon=map:9 gtcombo.internalorm=1")
		if len(data) >= 62 * 1024 ** 2:
			raise ValueError("The internal C20 recovery kernel and ramdisk exceed the recovery FAT.")
		with open(join(output, "gtcombo-internal-orm.img"), "wb") as target:
			target.write(data)

	@staticmethod
	def plan(image, output):
		plan = {"board": "gtcombo", "size": getsize(image), "sha256": checksum(image), "parts": {}}
		with open(image, "rb") as source:
			plan["head"] = source.read(34 * 512).hex()
			source.seek(-33 * 512, 2)
			plan["tail"] = source.read().hex()
			for name, start, count in imageExtents(plan):
				plan["parts"][name] = imageDigest(source, start * 512, count * 512)
		partitionTables(plan, plan["size"])
		with open(output, "w", encoding="ascii") as target:
			dump(plan, target, separators=(",", ":"))


if __name__ == "__main__":
	if argv[1] == "recovery":
		C20Images.recovery(*argv[2:])
	elif argv[1] == "plan":
		C20Images.plan(*argv[2:])
	else:
		raise SystemExit("Expected recovery or plan.")
