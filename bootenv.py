from os import fsync
from struct import pack, unpack_from
from zlib import crc32


ENV_SIZE = 65536
STOCK = b"ddr_auto_fast_boot_check 6 0 0 50;run storeboot"
EMMC_BOOT = b"setenv gtxdirect; setenv gtxmenuif mmc; setenv gtxmenudev 1:1; if fatload mmc 1:1 06000000 gtx/bootmenu.scr; then autoscr 06000000; fi"
EMMC_DIRECT = EMMC_BOOT.replace(b"setenv gtxdirect;", b"setenv gtxdirect 1;", 1)
USB_ARGS = "console=tty1 console=ttyS0,115200n8 rdinit=/init root=/dev/ram0 ro"
USB_BOOT_ORIGINAL = (
	"setenv gtxargs ${bootargs}; if usb start; then for gtxdev in 1 0 2 3; do "
	"for gtximg in recovery boot; do if fatload usb ${gtxdev}:1 ${loadaddr} gtx/${gtximg}.img; then "
	"if fatload usb ${gtxdev}:1 0x1000000 gtx/gtx.dtb; then "
	f"setenv bootargs {USB_ARGS}; bootm ${{loadaddr}}; fi; fi; done; done; fi; "
	"setenv bootargs ${gtxargs}; setenv gtxargs; setenv gtxdev; setenv gtximg"
).encode()
# The stock environment can already contain the earlier USB boot sequence.
# Draw the optional bitmap at the kernel load address before loading the kernel.
USB_BOOT_V13 = USB_BOOT_ORIGINAL.replace(
	b"for gtximg in recovery boot; do ",
	b"for gtximg in recovery boot; do if test ${gtximg} = boot; then "
	b"if fatload usb ${gtxdev}:1 ${loadaddr} gtx/splash.bmp; then "
	b"bmp display ${loadaddr}; bmp scale; fi; fi; ",
)
# Keep the script outside the 64 MiB raw kernel load window (0x1080000..0x5080000).
# Recovery-only sticks and released file-kernel sticks retain their original path.
USB_BOOT = USB_BOOT_V13.replace(
	b"for gtximg in recovery boot; do ",
	b"if fatsize usb ${gtxdev}:1 gtx/raw-kernel-v1; then "
	b"if fatload usb ${gtxdev}:1 06000000 gtx/bootmenu.scr; then "
	b"setenv gtxdirect 1; setenv gtxmenuif usb; setenv gtxmenudev ${gtxdev}:1; "
	b"autoscr 06000000; setenv gtxdirect; setenv gtxmenuif; setenv gtxmenudev; fi; "
	b"else for gtximg in recovery boot; do ",
).replace(b"done; done; fi;", b"done; fi; done; fi;").replace(b"gtxargs", b"gtxsavedargs")
ATV_BOOT = (
	"if store read boot 0x1000000 0xfe0000 0x20000; then "
	"if store read boot ${loadaddr} 0 0xfe0000; then "
	"setenv bootargs console=tty1 console=ttyS0,115200n8 root=179:18 rootfstype=ext4 rootwait rw; "
	"bootm ${loadaddr}; fi; fi"
).encode()
MENU_PREFIX = b"run gtx_menu;"
# The factory boot loader starts the newer U-Boot that gtx-uboot keeps at the end
# of the env partition, if its CRC32 matches. That U-Boot starts from USB, or
# returns, and the factory boot loader starts the internal system without USB.
# Otherwise the factory boot loader runs gtx_bootcmd itself.
CHAIN_BOOT = b"store read env 0x01000000 0x5ff000 0x200004; if crc32 0x01000000 0x200000 0x00f00000 && cmp.l 0x00f00000 0x01200000 1; then go 0x01000000; run gtx_internal; fi; run gtx_bootcmd"
# Chain commands written by earlier versions, still recognised and replaced.
OLD_CHAIN_BOOTS = (b"store read env 0x01000000 0x5ff000 0x200004; if crc32 0x01000000 0x200000 0x00f00000 && cmp.l 0x00f00000 0x01200000 1; then go 0x01000000; fi; run gtx_bootcmd",)
CHAIN_BOOTS = (CHAIN_BOOT,) + OLD_CHAIN_BOOTS
MENU_USB_FALLBACK = b'if test "x${gtxmenuinternal}" != x1; then run gtx_usb; fi;'
# Partition 1 is the proposed FAT boot partition on a GTX Enigma2 GPT disk.
# The factory Android disk has no FAT STARTUP there. Pick one source for both
# the menu and its slot list, even if the internal menu file is missing.
MENU_BOOT_ORIGINAL = (
	'setenv gtxmenuinternal; setenv gtxmenuif; setenv gtxmenudev; '
	'if fatsize mmc 1:1 STARTUP; then if itest.l ${filesize} -gt 0; then '
	'setenv gtxmenuinternal 1; setenv gtxmenuif mmc; setenv gtxmenudev 1:1; fi; fi; '
	'if test -z "${gtxmenuinternal}"; then if usb start; then for gtxprobe in 1 0 2 3; do '
	'if test -z "${gtxmenuif}"; then if fatsize usb ${gtxprobe}:1 STARTUP; then '
	'if itest.l ${filesize} -gt 0; then setenv gtxmenuif usb; setenv gtxmenudev ${gtxprobe}:1; fi; fi; fi; '
	'done; fi; fi; if test -n "${gtxmenuif}"; then if fatsize ${gtxmenuif} ${gtxmenudev} gtx/bootmenu.scr; then '
	'if itest.l ${filesize} -le 10000; then if fatload ${gtxmenuif} ${gtxmenudev} ${loadaddr} gtx/bootmenu.scr; then '
	'autoscr ${loadaddr}; fi; fi; fi; fi; setenv gtxmenuif; setenv gtxmenudev; setenv gtxprobe'
).encode()
MENU_BOOT_V11 = MENU_BOOT_ORIGINAL.replace(
	b'if fatsize usb ${gtxprobe}:1 STARTUP; then ',
	b'if fatsize usb ${gtxprobe}:1 gtx/openatv-root.ext4.gz; then true; '
	b'elif fatsize usb ${gtxprobe}:1 gtx/boot.img && fatsize usb ${gtxprobe}:1 gtx/bootmenu.bin && '
	b'fatsize usb ${gtxprobe}:1 gtx/bootmenu.scr && fatsize usb ${gtxprobe}:1 STARTUP; then ',
)
MENU_BOOT_V13 = MENU_BOOT_V11.replace(b'test -z "${gtxmenuinternal}"', b'test x${gtxmenuinternal} = x').replace(b'test -z "${gtxmenuif}"', b'test x${gtxmenuif} = x').replace(b'test -n "${gtxmenuif}"', b'test x${gtxmenuif} != x')
MENU_BOOT = MENU_BOOT_V13.replace(
	b'elif fatsize usb ${gtxprobe}:1 gtx/boot.img && ',
	b'elif fatsize usb ${gtxprobe}:1 gtx/raw-kernel-v1 || fatsize usb ${gtxprobe}:1 gtx/boot.img; then if ',
).replace(b'done; fi; fi;', b'fi; done; fi; fi;').replace(b'${loadaddr}', b'06000000')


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


def bootCommand(values):
	return values.get(b"gtx_bootcmd", b"") if values.get(b"bootcmd") in CHAIN_BOOTS else values.get(b"bootcmd", b"")


def chainEnv(values):
	values[b"gtx_bootcmd"] = values[b"bootcmd"]
	values[b"gtx_internal"] = values[b"bootcmd"].rpartition(b";")[2]
	values[b"bootcmd"] = CHAIN_BOOT
	return values


def makeEnv(raw, usb, atv, menu=None):
	values = decodeEnv(raw)
	if values.get(b"bootcmd") in CHAIN_BOOTS:
		values[b"bootcmd"] = values.get(b"gtx_bootcmd", b"")
	elif b"gtx_bootcmd" in values:
		raise ValueError("Conflicting GTX boot variables found.")
	current = values.get(b"bootcmd", b"")
	if b"gtx_emmc" in values:
		if atv or current not in (b"run gtx_usb;run gtx_emmc", b"run gtx_emmc") or values[b"gtx_emmc"] not in (EMMC_BOOT, EMMC_DIRECT) or values.get(b"gtx_usb") not in (None, USB_BOOT):
			raise ValueError("The installed eMMC boot configuration is unsupported.")
		if usb:
			values[b"gtx_usb"] = USB_BOOT
		else:
			values.pop(b"gtx_usb", None)
		if menu is not None:
			values[b"gtx_emmc"] = EMMC_BOOT if menu else EMMC_DIRECT
		values[b"bootcmd"] = b"run gtx_usb;run gtx_emmc" if usb else b"run gtx_emmc"
		return encodeEnv(chainEnv(values))
	hadMenu = current.startswith(MENU_PREFIX)
	base = current.removeprefix(MENU_PREFIX)
	if hadMenu and base.startswith(MENU_USB_FALLBACK):
		base = b"run gtx_usb;" + base.removeprefix(MENU_USB_FALLBACK)
	validCommands = {STOCK, b"run gtx_usb;run gtx_stock", b"run gtx_usb;run gtx_atv", b"run gtx_atv"}
	if base not in validCommands or (base != STOCK and values.get(b"gtx_stock") != STOCK) or hadMenu != bool(values.get(b"gtx_menu")):
		raise ValueError("The existing boot command is unsupported.")
	reserved = {b"gtx_stock": STOCK, b"gtx_usb": USB_BOOT, b"gtx_atv": ATV_BOOT, b"gtx_menu": MENU_BOOT}
	priorCommands = {b"gtx_usb": (USB_BOOT_ORIGINAL, USB_BOOT_V13), b"gtx_menu": (MENU_BOOT_ORIGINAL, MENU_BOOT_V11, MENU_BOOT_V13)}
	if any(values.get(key) and values[key] != value and values[key] not in priorCommands.get(key, ()) for key, value in reserved.items()):
		raise ValueError("Conflicting GTX boot variables found.")
	for key in reserved:
		values.pop(key, None)
	if usb or atv:
		values[b"gtx_stock"] = STOCK
	if usb:
		values[b"gtx_usb"] = USB_BOOT
	if atv:
		values[b"gtx_atv"] = ATV_BOOT
	if menu is None:
		menu = hadMenu
	if menu:
		values[b"gtx_menu"] = MENU_BOOT
	usbCommand = MENU_USB_FALLBACK if menu else b"run gtx_usb;"
	internalCommand = b"run gtx_atv" if atv else b"run gtx_stock" if usb else STOCK
	values[b"bootcmd"] = (MENU_PREFIX if menu else b"") + (usbCommand if usb else b"") + internalCommand
	if values[b"bootcmd"] == STOCK:
		values.pop(b"gtx_bootcmd", None)
		values.pop(b"gtx_internal", None)
		return encodeEnv(values)
	return encodeEnv(chainEnv(values))


def encodeEnv(values):
	body = b"\0".join(key + b"=" + value for key, value in values.items()) + b"\0\0"
	if len(body) > ENV_SIZE - 4:
		raise ValueError("U-Boot environment is full.")
	body = body.ljust(ENV_SIZE - 4, b"\0")
	return pack("<I", crc32(body)) + body


def commitEnv(path, before, after):
	decodeEnv(after)
	with open(path, "r+b", buffering=0) as target:
		if target.read(ENV_SIZE) != before:
			raise ValueError("The boot environment changed before writing.")
		target.seek(0)
		if target.write(after) != ENV_SIZE:
			raise OSError("Incomplete U-Boot environment write.")
		fsync(target.fileno())
		target.seek(0)
		if target.read(ENV_SIZE) != after:
			raise OSError("U-Boot environment read-back verification failed.")
