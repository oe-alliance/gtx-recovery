from bz2 import BZ2File
from contextlib import contextmanager
from ctypes import CDLL, get_errno
from os import chdir, chmod, chroot, fsencode, fsync, rmdir, setxattr, stat, strerror, sync
from os.path import abspath, basename, isdir, isfile, islink, join
from struct import unpack_from
from subprocess import run
from sys import argv, executable, path as modulePath
from tarfile import open as openTar
from tempfile import TemporaryDirectory, mkdtemp
from zipfile import BadZipFile, ZIP_DEFLATED, ZIP_STORED, ZipFile
from rawkernel import RawKernel
from storage import plain, targetBoard, textFile, usbProperty


ROOT_DEVICE = "/dev/mmcblk0p10"
KERNEL_DEVICE = "/dev/mmcblk0p9"
SLOTS = range(1, 9)


def slotMembers(archive, model="gtxcombo"):
	receiver = "C20" if model == "gtcombo" else "GTX"
	files = [x.filename for x in archive.infolist() if not x.is_dir()]
	if len(files) == 1 and files[0].lower().endswith(".img"):
		return None
	if model == "gtcombo" and len(files) == 2:
		image, checksum = sorted(files)
		if image.lower().endswith(".img") and checksum == image + ".sha256":
			return None
	payload = sorted(x for x in files if basename(x) in ("kernel.bin", "rootfs.tar.bz2"))
	for prefix in (f"{model}/", ""):
		kernel, root = (f"{prefix}kernel.bin", f"{prefix}rootfs.tar.bz2")
		if payload == [kernel, root]:
			for name in (kernel, root):
				entry = archive.getinfo(name)
				if not entry.file_size or entry.flag_bits & 1 or entry.compress_type not in (ZIP_STORED, ZIP_DEFLATED):
					raise ValueError(f"Choose an unencrypted {receiver} flash ZIP with complete kernel and root filesystem files.")
			return kernel, root
	raise ValueError(f"Choose a {receiver} disk IMG or a {receiver} ZIP containing kernel.bin and rootfs.tar.bz2.")


def isSlotImage(path):
	if path.lower().endswith(".zip"):
		try:
			with ZipFile(plain(path)) as archive:
				return slotMembers(archive) is not None
		except BadZipFile as error:
			raise ValueError("The selected ZIP is damaged or incomplete.") from error
	return False


def slotLayout():
	targetBoard()
	if (usbProperty("mmcblk0p1", "LABEL"), usbProperty("mmcblk0p8", "LABEL"), usbProperty("mmcblk0p10", "LABEL"), usbProperty("mmcblk0p10", "TYPE")) != ("GTXSTARTUP", "GTXORM", "GTXDATA", "ext4"):
		return False
	for device, name, start in (("mmcblk0p9", "linuxkernel", RawKernel.EMMC_START), ("mmcblk0p10", "rootfs", RawKernel.EMMC_ROOT_START)):
		base = join("/sys/class/block", device)
		if f"PARTNAME={name}" not in textFile(join(base, "uevent")).splitlines() or int(textFile(join(base, "start"))) != start:
			raise ValueError("The internal GTX slot partition layout could not be verified.")
	if int(textFile("/sys/class/block/mmcblk0p9/size")) * 512 != RawKernel.SIZE:
		raise ValueError("The shared GTX kernel partition has an unexpected size.")
	return True


@contextmanager
def slotMount(writable=False, parent="/mnt"):
	directory = mkdtemp(dir=parent, prefix="orm-slots-")
	try:
		options = "rw,nodev,nosuid,noexec" if writable else "ro,noload,nodev,nosuid,noexec"
		run(("/bin/busybox", "mount", "-t", "ext4", "-o", options, ROOT_DEVICE, directory), check=True)
		try:
			yield directory
		finally:
			run(("/bin/busybox", "umount", directory), check=True)
	finally:
		rmdir(directory)  # Never recursively clean up a mount point.


def internalSlots():
	if not slotLayout():
		return []
	with slotMount() as directory:
		return [x for x in SLOTS if isdir(join(directory, f"linuxrootfs{x}")) and not islink(join(directory, f"linuxrootfs{x}"))]


def readKernel(archive, name, compatible=b"gtmedia,gtx-combo"):
	if archive.getinfo(name).file_size != RawKernel.SIZE:
		raise ValueError("The ZIP does not contain a complete raw kernel.")
	kernel = archive.read(name)
	RawKernel.checkBoot(kernel)
	tree = kernel[RawKernel.DTB_OFFSET:]
	size = unpack_from(">I", tree, 4)[0]
	if tree[:4] != bytes.fromhex("d00dfeed") or not 40 <= size <= len(tree) or compatible + b"\0" not in tree[:size]:
		raise ValueError("The kernel has no matching receiver device tree.")
	return kernel


def extractRoot(source, directory, model="gtxcombo"):
	# Run in a separate process. Absolute links in an OE rootfs resolve inside the new slot.
	with ZipFile(source) as archive, archive.open(slotMembers(archive, model)[1]) as member, BZ2File(member) as data:
		modulePath.clear()  # Never import Python modules from the restored image.
		chroot(directory)
		chdir("/")
		chmod("/", 0o755)
		attributes = []
		with openTar(fileobj=data, mode="r|") as root:
			def members():
				for entry in root:
					for key, value in entry.pax_headers.items():
						if key.startswith("SCHILY.xattr."):
							attributes.append((entry.name, key.removeprefix("SCHILY.xattr."), value.encode("utf-8", "surrogateescape")))
					yield entry

			root.extractall("/", members=members(), numeric_owner=True, filter="fully_trusted")
		# chown during extraction can clear file capabilities. Restore them after ownership.
		for name, key, value in attributes:
			setxattr(name, key, value, follow_symlinks=False)
		while data.read(1024 * 1024):
			pass  # Finish checking the compressed stream and ZIP CRC.
		with open("/usr/lib/enigma.info", encoding="utf-8") as info:
			matches = any(x.rstrip() in (f"machinebuild='{model}'", f'machinebuild="{model}"', f"machinebuild={model}") for x in info)
		if not matches or not isfile("/usr/bin/enigma2") or not isfile("/sbin/init") or not stat("/usr/bin/enigma2").st_mode & 0o111:
			raise ValueError(f"The root filesystem is not a bootable {model} Enigma2 image.")


def exchangeSlots(stage, target):
	# renameat2(RENAME_EXCHANGE) keeps the existing slot in place until the new tree is complete.
	libc = CDLL(None, use_errno=True)
	if libc.renameat2(-100, fsencode(stage), -100, fsencode(target), 2):
		raise OSError(strerror(get_errno()))


def writeKernel(device, data):
	device.seek(0)
	if device.write(data) != len(data):
		raise OSError("Incomplete kernel write.")
	device.flush()
	fsync(device.fileno())
	device.seek(0)
	if device.read(len(data)) != data:
		raise OSError("The shared kernel did not pass read-back verification.")


def restoreSlot(path, slot, progress, model="gtxcombo", compatible=b"gtmedia,gtx-combo", checkLayout=slotLayout):
	if slot not in SLOTS or not checkLayout():
		raise ValueError("The selected internal Enigma2 slot is unavailable.")
	with open(plain(path), "rb") as source, ZipFile(source) as archive, slotMount(writable=True, parent="/run" if model == "gtcombo" else "/mnt") as directory:
		target = join(directory, f"linuxrootfs{slot}")
		if not isdir(target) or islink(target):
			raise ValueError("The selected slot directory is unavailable.")
		progress(f"Checking the image for slot {slot}")
		kernel = readKernel(archive, slotMembers(archive, model)[0], compatible)
		with TemporaryDirectory(dir=directory, prefix=".orm-slot-") as stage:
			progress(f"Unpacking the root filesystem for slot {slot}")
			fd = source.fileno()
			result = run((executable, abspath(__file__), f"/proc/self/fd/{fd}", stage, model), pass_fds=(fd,), capture_output=True, text=True)
			if result.returncode:
				raise ValueError(result.stderr.strip().splitlines()[-1] if result.stderr.strip() else "Could not unpack the root filesystem.")
			sync()
			if slot == 1:
				with open(KERNEL_DEVICE, "r+b", buffering=0) as device:
					before = device.read(RawKernel.SIZE)
					if len(before) != RawKernel.SIZE:
						raise OSError("Could not read the previous shared kernel.")
					try:
						if before != kernel:
							progress("Writing and checking the shared kernel")
							writeKernel(device, kernel)
						exchangeSlots(stage, target)
					except OSError:
						if before != kernel:
							writeKernel(device, before)
						raise
			else:
				exchangeSlots(stage, target)
			sync()


if __name__ == "__main__":
	extractRoot(*argv[1:])
