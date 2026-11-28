"""Boot order for the GT Combo C20 factory Android layout."""
from hashlib import sha256
from os import fsync, major, makedirs, minor, replace, stat, unlink
from os.path import basename, dirname, exists, join, realpath
from re import fullmatch, search
from stat import S_ISBLK
from tempfile import NamedTemporaryFile
from bootenv import ENV_SIZE, decodeEnv, encodeEnv
from storage import textFile


class C20BootOrder:
	hook = b"run c20_sd; "
	android = b"run storeboot"
	scratch = (b"c20_root", b"c20_args")

	@staticmethod
	def command(partuuid):
		if partuuid is None:
			selectRoot = "part uuid mmc 0:2 c20_root"
			marker = "GTC20SD.ID"
			capability = " gtcombo.sdpartuuid=1"
		else:
			if not fullmatch("[0-9a-f]{8}-02", partuuid):
				raise ValueError("Invalid C20 SD partition identifier.")
			selectRoot = f"setenv c20_root {partuuid}"
			marker = f"gtc20/{partuuid[:8]}.id"
			capability = ""
		# Only data files are loaded. Return to the existing storeboot on failure.
		return (
			f"if fatload mmc 0:1 01080000 {marker} 1; then if {selectRoot}; then "
			"if fatload mmc 0:1 06000000 kernel.img; then "
			"if fatload mmc 0:1 ${dtb_mem_addr} dtb.img; then "
			"setenv c20_args \"${bootargs}\"; "
			f"setenv bootargs \"root=PARTUUID=${{c20_root}} rootfstype=ext4 rootwait rw console=ttyS0,115200n8 fbcon=map:9 vout=1080p60hz,dis{capability}\"; "
			"if test -n \"${ethaddr}\"; then setenv bootargs \"${bootargs} mac=${ethaddr}\"; fi; "
			"bootm 06000000; setenv bootargs \"${c20_args}\"; setenv c20_args; "
			"fi; fi; fi; fi; setenv c20_root"
		).encode("ascii")

	@classmethod
	def settings(cls, raw):
		values = decodeEnv(raw)
		current = values.get(b"bootcmd", b"")
		enabled = cls.hook in current
		original = current.replace(cls.hook + cls.android, cls.android, 1)
		if not fullmatch(rb"\s*(?:ddr_auto_fast_boot_check\s+[0-9]+\s+[0-9]+\s+[0-9]+\s+[0-9]+\s*;\s*)?run storeboot\s*;?\s*", original) or not values.get(b"storeboot"):
			raise ValueError("Unknown C20 Android boot command. Run Check-C20-Backup on the PC for review.")
		if any(x in values for x in cls.scratch) or enabled != (b"c20_sd" in values):
			raise ValueError("Conflicting C20 boot variables.")
		pair = None
		if enabled:
			script = values[b"c20_sd"]
			match = search(rb"gtc20/([0-9a-f]{8})\.id ", script)
			if match:
				pair = f"{match[1].decode('ascii')}-02"
			if script != cls.command(pair):
				raise ValueError("Unrecognised C20 SD boot configuration.")
		return values, original, enabled, pair

	@classmethod
	def change(cls, raw, enable, pair=None):
		values, original, enabled, currentPair = cls.settings(raw)
		if enable == enabled and (not enable or pair == currentPair):
			return raw
		if enable:
			address = values.get(b"dtb_mem_addr")
			# The one-time SD boot also uses this address, which BL33 can set at runtime.
			if address is not None and (not fullmatch(rb"(?:0x)?[0-9a-fA-F]{1,8}", address) or not int(address, 16)):
				raise ValueError("Invalid C20 device-tree load address.")
			values[b"c20_sd"] = cls.command(pair)
			values[b"bootcmd"] = original.replace(cls.android, cls.hook + cls.android, 1)
		else:
			del values[b"c20_sd"]
			values[b"bootcmd"] = original
		return encodeEnv(values)

	@staticmethod
	def read(devices, layout):
		disk = basename(devices["emmc"])
		part = "/sys/class/block/env"
		if not {"env", "boot", "system", "data"} <= layout.keys() or dirname(realpath(part)) != realpath(join("/sys/class/block", disk)):
			raise ValueError("Cannot identify the factory Android env partition on this internal eMMC.")
		info = stat("/dev/env")
		if not S_ISBLK(info.st_mode) or textFile(join(part, "dev")) != f"{major(info.st_rdev)}:{minor(info.st_rdev)}":
			raise ValueError("The eMMC env device does not match the kernel partition.")
		with open("/dev/env", "rb", buffering=0) as source:
			raw = source.read(ENV_SIZE)
			decodeEnv(raw)
			# Do not treat redundant copies or other vendor formats as a single environment.
			while chunk := source.read(256 * 1024):
				if chunk.strip(b"\x00\xff"):
					raise ValueError("Additional data in the env partition requires review before changing boot order.")
		return raw

	@staticmethod
	def saveSnapshot(boot, cid, raw):
		folder = join(boot, "gtcombo-env", cid)
		makedirs(folder, exist_ok=True)
		path = join(folder, f"{sha256(raw).hexdigest()}.bin")
		if not exists(path):
			with NamedTemporaryFile(dir=folder, delete=False) as copy:
				tmp = copy.name
				try:
					copy.write(raw)
					copy.flush()
					fsync(copy.fileno())
				except OSError:
					unlink(tmp)
					raise
			try:
				replace(tmp, path)
			finally:
				if exists(tmp):
					unlink(tmp)
		with open(path, "rb") as check:
			if check.read(ENV_SIZE + 1) != raw:
				raise OSError("Could not verify the eMMC environment backup on the SD card.")
