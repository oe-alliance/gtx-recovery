from gzip import compress
from os.path import join
from sys import argv
from bootimage import bootImage
from imageparts import readFile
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


if __name__ == "__main__":
	if argv[1] == "recovery":
		C20Images.recovery(*argv[2:])
	else:
		raise SystemExit("Expected recovery.")
