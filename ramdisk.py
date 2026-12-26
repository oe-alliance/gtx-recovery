from glob import glob
from gzip import compress
from io import BytesIO
from os import lstat, readlink
from os.path import dirname, isfile, islink, join, lexists, normpath, relpath
from stat import S_IFCHR, S_IFDIR, S_IFLNK, S_IFREG, S_ISREG
from sys import argv
from bootimage import dependencies, writeEntry


def archive(entries):
	for name in tuple(entries):
		parent = dirname(name)
		while parent:
			entries.setdefault(parent, (S_IFDIR | 0o755,))
			parent = dirname(parent)
	buffer = BytesIO()
	for inode, name in enumerate(sorted(entries), 1):
		writeEntry(buffer, inode, name, *entries[name])
	writeEntry(buffer, len(entries) + 1, "TRAILER!!!", 0)
	return buffer.getvalue()


class Ramdisk:
	def __init__(self, root):
		self.root = root
		self.entries = {x: (S_IFDIR | 0o755,) for x in ("proc", "sys", "run", "mnt", "etc", "dev")}
		self.entries["tmp"] = (S_IFDIR | 0o1777,)
		self.entries["dev/console"] = (S_IFCHR | 0o600, b"", 5, 1)
		self.entries["dev/null"] = (S_IFCHR | 0o666, b"", 1, 3)

	def install(self, name):
		if name in self.entries:
			return
		path = join(self.root, name)
		if islink(path):
			target = readlink(path)
			self.entries[name] = (S_IFLNK | 0o777, target.encode())
			resolved = normpath(join("/", dirname(name), target)).lstrip("/")
			self.install(resolved)
		else:
			mode = lstat(path).st_mode
			if not S_ISREG(mode):
				raise ValueError(f"Expected a regular file at {path}")
			with open(path, "rb") as source:
				data = source.read()
			self.entries[name] = (mode, data)
			for library in dependencies(data):
				for directory in ("lib", "usr/lib"):
					entry = join(directory, library)
					if lexists(join(self.root, entry)):
						self.install(entry)
						break
				else:
					raise FileNotFoundError(f"{name} requires {library}")

	def common(self, ethernetFirmware=True):
		for name in ("bin/busybox.nosuid", "lib/ld-linux-aarch64.so.1", "sbin/blkid.util-linux"):
			self.install(name)
		if ethernetFirmware:
			for chip in ("8153a-2", "8153a-3", "8153a-4", "8153b-2", "8153c-1"):
				self.install(f"lib/firmware/rtl_nic/rtl{chip}.fw")
		self.entries["sbin/blkid"] = (S_IFLNK | 0o777, b"blkid.util-linux")
		applets = ("busybox", "sh", "awk", "cat", "chmod", "cp", "cut", "date", "dd", "echo", "grep", "head", "hostname", "ifconfig", "ip", "kill", "mkdir", "mount", "mv", "readlink", "rm", "seq", "sha256sum", "sleep", "sync", "umount", "uname")
		for name in applets:
			self.entries[join("bin", name)] = (S_IFLNK | 0o777, b"busybox.nosuid")
		self.entries["usr/bin/setsid"] = (S_IFLNK | 0o777, b"/bin/busybox.nosuid")

	def script(self, name, source):
		with open(join(dirname(__file__), source), "rb") as script:
			self.entries[name] = (S_IFREG | 0o755, script.read())

	def recovery(self):
		for name in ("usr/bin/python3.14", "usr/bin/ir-keytable", "bin/kmod", "usr/sbin/mkfs.vfat", "etc/rc_keymaps/gtxcombo.toml", "etc/ssl/certs/ca-certificates.crt", "usr/sbin/gtx-hdmimode", "usr/sbin/gtx-ir-keymap", "usr/lib/libgtx-recovery-ui.so"):
			self.install(name)
		self.entries["sbin/mkfs.vfat"] = (S_IFLNK | 0o777, b"/usr/sbin/mkfs.vfat")
		with open(join(dirname(__file__), "python-runtime.list"), encoding="ascii") as listing:
			for line in listing:
				self.install(line.strip())
		for module in ("meson-ir", "ir-nec-decoder"):
			matches = glob(join(self.root, "lib/modules/*/kernel/**", f"{module}.ko*"), recursive=True)
			if len(matches) != 1:
				raise ValueError(f"Expected one {module} kernel module, found {matches}")
			self.install(relpath(matches[0], self.root))
		for path in glob(join(self.root, "lib/modules/*/modules.*")):
			if isfile(path):
				self.install(relpath(path, self.root))
		self.entries["sbin/modprobe"] = (S_IFLNK | 0o777, b"/bin/kmod")
		self.script("init", "init.sh")
		self.script("sbin/gtx-rescue-network", "recovery-network.sh")
		self.script("usr/bin/gtx-recovery", "recovery.py")
		for name in ("backupspace", "bootenv", "emmcinstall", "gtxuboot", "rawkernel", "rescueimage", "slotimage", "storage"):
			self.script(join("usr/bin", f"{name}.py"), f"{name}.py")


def main():
	root, destination = argv[1:]
	for name in ("slot", "orm"):
		disk = Ramdisk(root)
		disk.common()
		if name == "slot":
			disk.script("init", "full-usb-init.sh")
			disk.script("slot-modules.sh", "slot-modules.sh")
		else:
			disk.recovery()
		with open(join(destination, f"{name}.cpio.gz"), "wb") as target:
			target.write(compress(archive(disk.entries), compresslevel=9, mtime=0))


if __name__ == "__main__":
	main()
