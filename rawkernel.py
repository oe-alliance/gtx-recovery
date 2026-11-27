from argparse import ArgumentParser
from hashlib import sha1
from struct import pack, unpack_from


class RawKernel:
	SIZE = 64 * 1024 * 1024
	DTB_SIZE = 128 * 1024
	DTB_OFFSET = SIZE - DTB_SIZE
	USB_START = 919552
	USB_ROOT_START = USB_START + SIZE // 512
	EMMC_START = 2162688
	EMMC_ROOT_START = EMMC_START + SIZE // 512

	@staticmethod
	def checkBoot(image):
		if len(image) < 2048 or image[:8] != b"ANDROID!":
			raise ValueError("Expected an Android v0 boot image.")
		kernelSize, _, ramSize, _, secondSize, _, _, page, version = unpack_from("<9I", image, 8)
		ramOffset = page + (kernelSize + page - 1) // page * page if page else 0
		end = ramOffset + ramSize
		if page != 2048 or version or secondSize or not kernelSize or not ramSize or end > len(image) or end > RawKernel.DTB_OFFSET:
			raise ValueError("The shared kernel needs a complete slot-aware initramfs.")
		if b"gtx.slotinit=1" not in image[64:576].split(b"\0", 1)[0].split():
			raise ValueError("The boot image does not support GTX rootfs slots.")
		checksum = sha1()
		for part in (image[page:page + kernelSize], image[ramOffset:end], b""):
			checksum.update(part)
			checksum.update(pack("<I", len(part)))
		if checksum.digest() != image[576:596]:
			raise ValueError("The boot image checksum is invalid.")
		return (end + page - 1) // page * page

	@staticmethod
	def buildImage(bootImage, deviceTree):
		end = RawKernel.checkBoot(bootImage)
		if len(deviceTree) < 40 or deviceTree[:4] != b"\xd0\x0d\xfe\xed" or unpack_from(">I", deviceTree, 4)[0] != len(deviceTree) or len(deviceTree) > RawKernel.DTB_SIZE:
			raise ValueError("Invalid or oversized GTX device tree.")
		if any(bootImage[end:]):
			raise ValueError("Unexpected data after the boot image.")
		return bootImage[:end].ljust(RawKernel.DTB_OFFSET, b"\0") + deviceTree.ljust(RawKernel.DTB_SIZE, b"\0")

	@staticmethod
	def main():
		parser = ArgumentParser(description="Build the shared raw GTX kernel partition, including its device tree.")
		parser.add_argument("bootImage")
		parser.add_argument("deviceTree")
		parser.add_argument("output")
		args = parser.parse_args()
		with open(args.bootImage, "rb") as source:
			bootImage = source.read()
		with open(args.deviceTree, "rb") as source:
			deviceTree = source.read()
		image = RawKernel.buildImage(bootImage, deviceTree)
		with open(args.output, "xb") as target:
			target.write(image)


if __name__ == "__main__":
	RawKernel.main()
