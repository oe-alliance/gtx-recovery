from hashlib import sha256
from json import load
from os.path import exists, join
from re import fullmatch
from bootenv import EMMC_BOOT, ENV_SIZE, decodeEnv, encodeEnv
from c20bootorder import C20BootOrder
from emmcinstall import ENV_OFFSET, FACTORY_REGIONS, TARGET, imageDigest, imageExtents, partitionTables, saveFactoryData, verifyFactoryData, writeInstallImage
from rescueimage import openInstallSource
from storage import plain, textFile, usbProperty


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
	def plan(bootMount):
		with bootMount() as boot:
			path = join(boot, "gtc20", "install.json")
			if not exists(path):
				raise ValueError("Use the recovery SD supplied with the C20 eMMC image for first installation.")
			with open(plain(path), encoding="ascii") as source:
				plan = load(source)
		if plan.get("board") != "gtcombo" or set(plan["parts"]) != {name for name, _, _ in imageExtents(plan)} or not all(fullmatch("[0-9a-f]{64}", x) for x in (plan["sha256"], *plan["parts"].values())):
			raise ValueError("The recovery SD has no matching C20 installation manifest.")
		partitionTables(plan, plan["size"])
		return plan

	@staticmethod
	def verifySource(image, plan, progress):
		if imageDigest(image, 0, plan["size"], progress=lambda n: progress(f"Checking C20 image   {n}%")) != plan["sha256"]:
			raise ValueError("Choose the C20 eMMC IMG or ZIP that matches this recovery SD.")

	@classmethod
	def install(cls, getState, sourceMount, filename, bootMount, plan, progress):
		cid, before, after = cls.receiver(getState(), plan)
		with bootMount(writable=True) as boot:
			snapshot = saveFactoryData(boot, cid, before, progress, cls.FACTORY)
		with bootMount() as boot:
			expected = verifyFactoryData(boot, cid, snapshot, before, after, progress, cls.FACTORY)
		with sourceMount() as medium, openInstallSource(plain(join(medium, filename)), plan["size"]) as image:
			cls.verifySource(image, plan, progress)
			if cls.receiver(getState(), plan) != (cid, before, after):
				raise ValueError("The target changed after confirmation.")
			with open(TARGET, "r+b", buffering=0) as disk:
				writeInstallImage(image, disk, plan, before, after, progress, preserveLogo=True)
				for name, start, count in FACTORY_REGIONS:
					if imageDigest(disk, start * 512, count * 512) != expected[name]:
						raise OSError(f"Installed factory data differs: {name}")
