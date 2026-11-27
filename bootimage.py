from hashlib import sha1
from struct import pack, pack_into, unpack_from


PAGE = 2048


def bootImage(kernel, ramdisk, cmdline=b""):
	# Android boot v0, the address convention of the working GT-Enigma USB image.
	header = bytearray(PAGE)
	header[:8] = b"ANDROID!"
	if len(cmdline) >= 512 or b"\0" in cmdline:
		raise ValueError("Invalid Android v0 kernel command line")
	header[64:64 + len(cmdline)] = cmdline
	pack_into("<10I", header, 8, len(kernel), 0x02000000, len(ramdisk), 0x01000000, 0, 0x00F00000, 0x10000, PAGE, 0, 0)
	digest = sha1()
	for data in (kernel, ramdisk, b""):
		digest.update(data)
		digest.update(pack("<I", len(data)))
	header[576:596] = digest.digest()
	return bytes(header) + b"".join(x.ljust((len(x) + PAGE - 1) // PAGE * PAGE, b"\0") for x in (kernel, ramdisk))


def dependencies(data):
	if data[:6] != b"\x7fELF\x02\x01":
		return []
	table = unpack_from("<Q", data, 32)[0]
	step, count = unpack_from("<HH", data, 54)
	segments = [unpack_from("<IIQQQQQQ", data, table + i * step) for i in range(count)]
	dynamic = next((x for x in segments if x[0] == 2), None)
	if dynamic is None:
		return []
	tags = [unpack_from("<QQ", data, i) for i in range(dynamic[2], dynamic[2] + dynamic[5], 16)]
	strings = next(value for tag, value in tags if tag == 5)
	load = next(x for x in segments if x[0] == 1 and x[3] <= strings < x[3] + x[5])
	base = strings - load[3] + load[2]
	return [data[base + x:data.index(b"\0", base + x)].decode("ascii") for tag, x in tags if tag == 1]


def writeEntry(archive, inode, name, mode, data=b"", major=0, minor=0):
	# Linux newc uses thirteen 8-digit hexadecimal fields and four-byte alignment.
	nameBytes = name.encode("ascii") + b"\0"
	fields = (inode, mode, 0, 0, 1, 0, len(data), 0, 0, major, minor, len(nameBytes), 0)
	archive.write(b"070701" + "".join(f"{x:08x}" for x in fields).encode("ascii") + nameBytes)
	archive.write(b"\0" * (-archive.tell() % 4))
	archive.write(data)
	archive.write(b"\0" * (-archive.tell() % 4))
