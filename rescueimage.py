from contextlib import contextmanager, nullcontext
from hashlib import file_digest, sha256
from os import fsync, replace, unlink
from os.path import basename, exists, join
from shutil import disk_usage
from struct import unpack_from
from tempfile import NamedTemporaryFile
from time import monotonic
from urllib.parse import urlsplit
from urllib.request import urlopen
from zipfile import BadZipFile, ZIP_DEFLATED, ZIP_STORED, ZipFile
from zlib import error as ZlibError


RESCUE_LIST = "https://raw.githubusercontent.com/oe-alliance/bootmenu/master/gtxcombo/rescue"


def downloadInstallArchive(url, directory, progress):
	# /tmp is tmpfs. Leave working memory for decompression, verification and the UI.
	with open("/proc/meminfo", encoding="ascii") as info:
		available = next(int(x.split()[1]) * 1024 for x in info if x.startswith("MemAvailable:"))
	budget = min(disk_usage(directory).free, available) - 128 * 1024 ** 2
	path = join(directory, "download.zip")
	progress("Downloading the image ZIP into memory")
	with urlopen(url, timeout=30) as source:
		header = source.headers.get("Content-Length")
		length = int(header) if header is not None else None
		message = "Insufficient free memory. Copy the image ZIP to USB and choose Use eMMC image on USB."
		if budget <= 0 or length is not None and length > budget:
			raise ValueError(message)
		count = 0
		lastUpdate = monotonic()
		with open(path, "xb") as target:
			while data := source.read(1024 * 1024):
				count += len(data)
				if count > budget:
					raise ValueError(message)
				target.write(data)
				if monotonic() - lastUpdate >= 0.5:
					progress(f"Downloading image ZIP   {count * 100 // length}%" if length else f"Downloaded {count // (1024 * 1024)} MiB")
					lastUpdate = monotonic()
		if length is not None and count != length:
			raise ValueError("The image ZIP download is incomplete.")
	return path


@contextmanager
def zippedImage(source):
	with ZipFile(source) as archive:
		files = archive.infolist()
		if len(files) != 1:
			raise ValueError("Choose a ZIP containing one GTX IMG.")
		entry = files[0]
		if entry.filename != basename(entry.filename) or not entry.filename.lower().endswith(".img") or entry.flag_bits & 1 or entry.compress_type not in (ZIP_DEFLATED, ZIP_STORED):
			raise ValueError("Choose a ZIP containing the matching GTX IMG.")
		with archive.open(entry) as image:
			yield image, entry.file_size


class ImageSlice:
	"""Seekable view of the contiguous install ZIP on a Rufus disk, including ZIP-wrapped disks."""
	def __init__(self, source, start, size):
		self.source = source
		self.start = start
		self.size = size
		self.position = 0

	def seekable(self):
		return True

	def tell(self):
		return self.position

	def seek(self, offset, whence=0):
		base = (0, self.position, self.size)[whence]
		if base + offset < 0:
			raise OSError("Seek before embedded ZIP.")
		self.position = base + offset
		return self.position

	def read(self, size=-1):
		remaining = max(0, self.size - self.position)
		self.source.seek(self.start + self.position)
		data = self.source.read(remaining if size < 0 else min(remaining, size))
		self.position += len(data)
		return data


@contextmanager
def openInstallSource(path, expectedSize):
	with open(path, "rb") as source:
		size = source.seek(0, 2)
		source.seek(0)
		try:
			outer = zippedImage(source) if path.lower().endswith(".zip") else nullcontext((source, size))
			with outer as (image, imageSize):
				if imageSize == expectedSize:
					yield image
					return
				header = image.read(512)
				if len(header) != 512 or header[:8] != b"GTXDUAL1" or header[510:] != b"\x55\xaa":
					raise ValueError("The selected image has changed or has the wrong size.")
				bootStart, bootSectors = unpack_from("<II", header, 454)
				start, length = unpack_from("<QQ", header, 8)
				if bootStart != 2048 or bootSectors not in (819200, 843776) or start < bootStart * 512 or length < 22 or start + length > min(imageSize, (bootStart + bootSectors) * 512):
					raise ValueError("Invalid GTX USB installation archive.")
				with zippedImage(ImageSlice(image, start, length)) as (internal, internalSize):
					if internalSize != expectedSize:
						raise ValueError("Choose the matching GTX internal image.")
					yield internal
		except (BadZipFile, ZlibError, EOFError) as error:
			raise ValueError("The image ZIP is damaged or incomplete.") from error


def rescueImageUrl(progress, urlList=None):
	progress("Reading the receiver image link")
	if urlList is None:
		urlList = "https://raw.githubusercontent.com/oe-alliance/bootmenu/master/gtxcombo/usbimage" if exists("/etc/gtx-usb-system-image") else RESCUE_LIST
	with urlopen(urlList, timeout=20) as source:
		entry = source.read(4097)
	if len(entry) > 4096:
		raise ValueError("The download entry is too long.")
	url = entry.decode("utf-8-sig").strip()
	address = urlsplit(url)
	if not url or any(x.isspace() for x in url) or address.scheme not in ("https", "http", "ftp") or not address.hostname:
		raise ValueError("The download entry must contain one download URL.")
	return url


def downloadRescueImage(url, medium, progress):
	destination = join(medium, "gtx-rescue-download.img")
	progress("Connecting to the image server")
	with urlopen(url, timeout=30) as source:
		length = source.headers.get("Content-Length")
		expected = int(length) if length is not None else None
		if expected is not None and expected > disk_usage(medium).free:
			raise ValueError("There is not enough free space on the selected USB partition.")
		header = source.read(512)
		if len(header) != 512 or header[510:] != b"\x55\xaa":
			raise ValueError("The download is not a partitioned disk image.")
		ends = [sum(unpack_from("<II", header, x + 8)) for x in range(446, 510, 16) if header[x + 4]]
		if not ends or not max(ends):
			raise ValueError("The disk image has no partitions.")
		streamHash = sha256(header)
		count = len(header)
		lastUpdate = monotonic()
		target = NamedTemporaryFile(prefix="gtx-rescue-", suffix=".part", dir=medium, delete=False)
		work = target.name
		try:
			with target:
				target.write(header)
				while data := source.read(1024 * 1024):
					target.write(data)
					streamHash.update(data)
					count += len(data)
					if monotonic() - lastUpdate >= 0.5:
						progress(f"Downloading image   {count * 100 // expected}%" if expected else f"Downloaded {count // (1024 * 1024)} MiB")
						lastUpdate = monotonic()
				target.flush()
				fsync(target.fileno())
			if count < max(ends) * 512 or count % 512 or expected is not None and count != expected:
				raise ValueError("The disk image download is incomplete.")
			progress("Reading the saved image back from USB")
			with open(work, "rb") as saved:
				if file_digest(saved, "sha256").digest() != streamHash.digest():
					raise ValueError("The USB copy differs from the download.")
			replace(work, destination)
		finally:
			try:
				unlink(work)
			except FileNotFoundError:
				pass
	return streamHash.hexdigest()
