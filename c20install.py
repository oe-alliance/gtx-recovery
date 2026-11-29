from contextlib import contextmanager
from hashlib import sha256
from json import load
from os.path import basename, exists, getsize, join
from re import fullmatch
from struct import unpack_from
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile
from zlib import error as ZlibError
from bootenv import EMMC_BOOT, ENV_SIZE, decodeEnv, encodeEnv
from c20bootorder import C20BootOrder
from emmcinstall import ENV_OFFSET, FACTORY_REGIONS, TARGET, imageDigest, imageExtents, partitionTables, saveFactoryData, verifyFactoryData, writeInstallImage
from rawkernel import RawKernel
from storage import BUFFER, plain, textFile, usbProperty


class C20Install:
	FEED = "https://raw.githubusercontent.com/oe-alliance/bootmenu/master/gtcombo/rescue"
	FACTORY = "C20-Factory"
	# Run the card's own C20 startup script. It supplies the root PARTUUID
	# even on BL33 variants without the 'part uuid' command.
	SD = b"if fatload mmc 0:1 03000000 GTC20SD.ID 1; then if fatload mmc 0:1 03000000 aml_autoscript; then autoscr 03000000; fi; fi"
	BOOT = b"run c20_sd;run c20_emmc"

	@staticmethod
	def installed():
		for part, label, sector in ((1, "bootoptions", 8192), (8, "recovery", 1966080), (9, "linuxkernel", 2162688), (10, "rootfs", 2293760)):
			base = f"/sys/class/block/mmcblk0p{part}"
			if not exists(join(base, "uevent")) or f"PARTNAME={label}" not in textFile(join(base, "uevent")).splitlines() or textFile(join(base, "start")) != str(sector):
				return False
		return textFile("/sys/class/block/mmcblk0p9/size") == "131072" and usbProperty("mmcblk0p1", "LABEL") == "GTXSTARTUP" and usbProperty("mmcblk0p8", "LABEL") == "GTXORM" and usbProperty("mmcblk0p10", "LABEL") == "GTXDATA" and usbProperty("mmcblk0p10", "TYPE") == "ext4"

	@classmethod
	def internalBootCommand(cls, devices):
		with open(devices["emmc"], "rb", buffering=0) as disk:
			disk.seek(ENV_OFFSET)
			return decodeEnv(disk.read(ENV_SIZE)).get(b"bootcmd") == cls.BOOT

	@staticmethod
	def loader(path):
		with open(path, "rb", buffering=0) as source:
			source.seek(512)
			data = source.read(4 * 1024 ** 2 - 512)
		if len(data) != 4 * 1024 ** 2 - 512 or len(set(data[:4096])) < 32:
			raise ValueError("Could not identify the C20 hardware bootloader.")
		return sha256(data).digest()

	@classmethod
	def receiver(cls, state, plan):
		card, cid, devices, sizes, layout = state
		if not card or devices["emmc"] != TARGET or textFile("/sys/class/block/mmcblk0/queue/logical_block_size") != "512":
			raise ValueError("Start the C20 recovery SD to install an internal disk image.")
		if cls.loader(devices["boot0"]) != cls.loader(devices["boot1"]):
			raise ValueError("The two hardware bootloader copies differ.")
		head, tail = partitionTables(plan, sizes["emmc"])
		with open(TARGET, "rb", buffering=0) as disk:
			primary = disk.read(len(head))
			disk.seek(-len(tail), 2)
			secondary = disk.read(len(tail))
			disk.seek(ENV_OFFSET)
			env = disk.read(ENV_SIZE)
		values = decodeEnv(env)
		if primary != head and secondary != tail and not cls.installed():
			for name, start, count in (*FACTORY_REGIONS, ("logo", 1318912, 16384)):
				if layout.get(name) != {"start": start, "sectors": count}:
					raise ValueError(f"Unrecognised C20 factory region: {name}.")
			if cls.loader(TARGET) != cls.loader(devices["boot0"]):
				raise ValueError("The factory loader does not match both hardware boot copies.")
		if values.get(b"bootcmd") != cls.BOOT:
			C20BootOrder.settings(env)
		if values.get(b"loadaddr") != b"1080000" or int(values.get(b"dtb_mem_addr", b"0"), 16) != 0x1000000:
			raise ValueError("Unexpected C20 kernel or device tree address.")
		values.update({b"bootcmd": cls.BOOT, b"c20_sd": cls.SD, b"c20_emmc": EMMC_BOOT})
		return cid, env, encodeEnv(values)

	@staticmethod
	@contextmanager
	def source(path):
		if path.lower().endswith(".zip"):
			with ZipFile(path) as archive:
				entries = archive.infolist()
				images = [entry for entry in entries if entry.filename.lower().endswith(".img")]
				if len(images) != 1 or images[0].filename != basename(images[0].filename):
					raise ValueError("Choose the C20 eMMC image ZIP.")
				entry = images[0]
				checkName = entry.filename + ".sha256"
				if len(entries) != 1 and (len(entries) != 2 or checkName not in archive.namelist()):
					raise ValueError("Invalid C20 eMMC image ZIP.")
				if any(x.flag_bits & 1 or x.compress_type not in (ZIP_STORED, ZIP_DEFLATED) for x in entries):
					raise ValueError("Choose an unencrypted C20 eMMC ZIP.")
				check = None
				if len(entries) == 2:
					with archive.open(checkName) as checksum:
						check = C20Install.checksum(checksum)
				with archive.open(entry) as image:
					try:
						yield image, entry.file_size, check
					except ZlibError as error:
						raise ValueError("The C20 eMMC image ZIP is damaged.") from error
		else:
			check = None
			if exists(path + ".sha256"):
				with open(plain(path + ".sha256"), "rb") as checksum:
					check = C20Install.checksum(checksum)
			with open(path, "rb") as image:
				yield image, getsize(path), check

	@staticmethod
	def checksum(source):
		line = source.read(1025)
		fields = line.split(maxsplit=1)
		if len(line) > 1024 or not fields or not fullmatch(b"[0-9a-f]{64}", fields[0]):
			raise ValueError("Invalid SHA-256 checksum for the eMMC image.")
		return fields[0].decode("ascii")

	@staticmethod
	def checkLayout(head, size, extents):
		if len(head) != 34 * 512 or head[512:520] != b"EFI PART" or unpack_from("<Q", head, 544)[0] != size // 512 - 1:
			raise ValueError("Choose the C20 eMMC image for internal installation.")
		# The writer preserves the factory regions and expands only the last partition.
		layout = sorted((*extents, *(part for part in FACTORY_REGIONS if part[0] != "rsv")), key=lambda part: part[1])
		for index, (name, start, count) in enumerate(layout):
			entry = head[1024 + index * 128:1024 + (index + 1) * 128]
			end = size // 512 - 34 if name == "rootfs" else start + count - 1
			guid = "a2a0d0ebe5b9334487c068b6b72699c7" if name in ("bootoptions", "recovery") else "af3dc60f838472478e793d69d8477de4"
			if entry[:16].hex() != guid or unpack_from("<QQQ", entry, 32) != (start, end, 0) or entry[56:].decode("utf-16le").rstrip("\0") != name:
				raise ValueError(f"Unexpected C20 eMMC partition: {name}.")

	@classmethod
	def checkImage(cls, path, bootMount, progress):
		with cls.source(path) as (image, size, expected):
			head = image.read(34 * 512)
			if head[512:520] != b"EFI PART":
				raise ValueError("Select the C20 -emmc.zip to install Enigma2 in internal storage.")
			plan = {"size": size, "head": head.hex(), "parts": {}}
			extents = imageExtents(plan)
			cls.checkLayout(head, size, extents)
			if expected is None and not path.lower().endswith(".zip"):
				# Older releases shipped the checksum on the SD instead of beside the IMG.
				with bootMount() as boot:
					legacy = join(boot, "gtc20", "install.json")
					if exists(legacy):
						with open(plain(legacy), encoding="ascii") as old:
							expected = load(old).get("sha256")
				if not expected:
					raise ValueError("Select the original C20 eMMC ZIP or keep the IMG and its .sha256 file together.")

			check = sha256(head)

			def read(sizeBytes, part=None):
				data = image.read(sizeBytes)
				if len(data) != sizeBytes:
					raise ValueError("Incomplete C20 eMMC image.")
				check.update(data)
				if part is not None:
					part.update(data)
				return data

			def readTo(end, part=None):
				while image.tell() < end:
					read(min(BUFFER, end - image.tell()), part)
					progress(f"Checking C20 image   {image.tell() * 100 // size}%")

			for name, sector, count in sorted(extents, key=lambda part: part[1]):
				start = sector * 512
				readTo(start)
				part = sha256()
				if name == "linuxkernel":
					header = read(2048, part)
					kernelSize, _, ramSize = unpack_from("<III", header, 8)
					bootSize = (kernelSize + 2047) // 2048 * 2048 + ramSize
					if header[:8] != b"ANDROID!" or bootSize > RawKernel.DTB_OFFSET - len(header):
						raise ValueError("The eMMC image has no valid slot kernel.")
					RawKernel.checkBoot(header + read(bootSize, part))
					readTo(start + RawKernel.DTB_OFFSET, part)
					tree = read(RawKernel.DTB_SIZE, part)
					length = unpack_from(">I", tree, 4)[0]
					if tree[:4] != bytes.fromhex("d00dfeed") or not 40 <= length <= len(tree) or b"gtmedia,gt-combo\0" not in tree[:length]:
						raise ValueError("The eMMC image does not contain the C20 device tree.")
				elif name in ("bootoptions", "recovery", "rootfs"):
					prefix = read(2048, part)
					if name == "rootfs":
						valid = prefix[1080:1082] == b"\x53\xef" and prefix[1144:1160].rstrip(b"\0") == b"GTXDATA"
					else:
						offset, label = (43, b"GTXSTARTUP") if name == "bootoptions" else (71, b"GTXORM")
						valid = prefix[510:512] == b"\x55\xaa" and prefix[offset:offset + 11].rstrip(b" ") == label
					if not valid:
						raise ValueError(f"The C20 image has no valid {name} filesystem.")
				readTo(start + count * 512, part)
				plan["parts"][name] = part.hexdigest()
			readTo(size - 33 * 512)
			tail = read(33 * 512)
			if image.read(1):
				raise ValueError("Incomplete C20 eMMC image.")
			plan["tail"] = tail.hex()
			plan["sha256"] = check.hexdigest()
			partitionTables(plan, size)
			if expected is not None and expected != plan["sha256"]:
				raise ValueError("The eMMC IMG failed its SHA-256 check. Select the original C20 eMMC ZIP.")
			return plan

	@staticmethod
	def verifySource(image, plan, progress):
		if imageDigest(image, 0, plan["size"], progress=lambda n: progress(f"Checking C20 image   {n}%")) != plan["sha256"]:
			raise ValueError("The selected eMMC image changed after confirmation.")

	@classmethod
	def install(cls, getState, sourceMount, filename, bootMount, plan, progress):
		cid, before, after = cls.receiver(getState(), plan)
		with bootMount(writable=True) as boot:
			snapshot = saveFactoryData(boot, cid, before, progress, cls.FACTORY)
		with bootMount() as boot:
			expected = verifyFactoryData(boot, cid, snapshot, before, after, progress, cls.FACTORY)
		with sourceMount() as medium, cls.source(plain(join(medium, filename))) as (image, size, _):
			if size != plan["size"]:
				raise ValueError("The selected eMMC image changed after confirmation.")
			cls.verifySource(image, plan, progress)
			if cls.receiver(getState(), plan) != (cid, before, after):
				raise ValueError("The target changed after confirmation.")
			with open(TARGET, "r+b", buffering=0) as disk:
				writeInstallImage(image, disk, plan, before, after, progress, preserveLogo=True)
				for name, start, count in FACTORY_REGIONS:
					if imageDigest(disk, start * 512, count * 512) != expected[name]:
						raise OSError(f"Installed factory data differs: {name}")
