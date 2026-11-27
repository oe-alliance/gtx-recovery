#!/bin/bash
# Called by the image recipe inside its empty, private work directory.
set -euo pipefail
export LC_ALL=C MTOOLS_SKIP_CHECK=1 PYTHONDONTWRITEBYTECODE=1
src=$(cd "$(dirname "$0")" && pwd)
rootTar=$1 kernel=$2 dtb=$3 ramfs=$4 menu=$5 assets=$6 output=$7 name=$8 title=$9
mkdir -p slots/linuxrootfs{1..8} startup/gtx usbboot/gtx orm/gtx/{install,menu-assets} release/gtxcombo
ln -s "$assets" board
parts() { python3 "$src/imageparts.py" "$@"; }

# ofgwrite and both disks share the same kernel and slot-1 contents.
parts kernel "$kernel" "$dtb" "$ramfs/slot.cpio.gz"
ln kernel.bin release/gtxcombo/kernel.bin
cp --reflink=auto "$rootTar" release/gtxcombo/rootfs.tar.bz2
(cd release && zip -q -6 "$name-ofgwrite.zip" gtxcombo/kernel.bin gtxcombo/rootfs.tar.bz2)
tar --numeric-owner --xattrs -xjpf "$rootTar" -C slots/linuxrootfs1
test -x slots/linuxrootfs1/usr/bin/enigma2
test -x slots/linuxrootfs1/sbin/init.sysvinit
test -x slots/linuxrootfs1/usr/sbin/gtx-hdmimode
test -L slots/linuxrootfs1/etc/rcS.d/S41gtx-multiboot
truncate -s 800M internal.ext4
mkfs.ext4 -q -b 4096 -m 0 -L GTXDATA -O ^orphan_file -d slots internal.ext4
e2fsck -fn internal.ext4
cp --sparse=always --reflink=auto internal.ext4 usb.ext4
tune2fs -U random -L GTX_OPENATV_USB usb.ext4
truncate -s 1536M usb.ext4
resize2fs usb.ext4
e2fsck -fn usb.ext4

writeSlots() {
    local dir=$1 uuid=$2 kernelDevice=$3 ormPart=$4 firstTitle=$5 s record extra label
    cp "$menu/bootmenu.bin" "$menu/bootmenu.scr" board/splash.bmp "$dir/gtx/"
    echo 'GTX raw kernel v1' > "$dir/gtx/raw-kernel-v1"
    printf 'default=0\ntimeout=5\n' > "$dir/bootconfig.txt"
    for s in {1..8}; do
        extra=' extra=true'; label=Enigma2
        if [[ $s == 1 ]]; then extra=''; label=$firstTitle; fi
        record="root=UUID=$uuid rootsubdir=linuxrootfs$s kernel=$kernelDevice kernelpolicy=slot1 rootfstype=ext4 rw rootwait$extra"
        echo "$record" > "$dir/STARTUP_$s"
        printf '\n[%s]\ncmd=%s\n' "$label" "$record" >> "$dir/bootconfig.txt"
    done
    cp "$dir/STARTUP_1" "$dir/STARTUP"
    echo "bootcmd=orm recovery gtx.orm=$ormPart gtx.system=UUID=$uuid" > "$dir/STARTUP_RECOVERY"
}
internalUuid=$(blkid -p -s UUID -o value internal.ext4)
usbUuid=$(blkid -p -s UUID -o value usb.ext4)
[[ -n $internalUuid && -n $usbUuid && $internalUuid != "$usbUuid" ]]
writeSlots startup "$internalUuid" /dev/mmcblk0p9 8 "$title"
writeSlots usbboot "$usbUuid" /dev/sda4 3 "$title USB"
echo "$internalUuid" > startup/gtx/grow-internal-rootfs
echo 'GTX raw slot data v1' > usbboot/gtx/grow-slot-data
echo 'GTX dual USB v1' > usbboot/gtx/usb-system-menu
echo 'bootcmd=run storeboot gtx.android=1' > usbboot/STARTUP_ANDROID

makeFat() {
    local image=$1 size=$2 bits=$3 label=$4 dir=$5
    truncate -s "$size" "$image"
    mkfs.vfat -F "$bits" -n "$label" "$image"
    mcopy -spi "$image" "$dir"/* ::/
    fsck.fat -n "$image"
}
makeFat startup.fat 32M 16 GTXSTARTUP startup
disk=compact.img
truncate -s 1921M "$disk"
sed 's/^start=2293760, type=/start=2293760, size=1638400, type=/' "$src/emmc-layout.sfdisk" | sfdisk "$disk"
# The transport root is 800 MiB. The install template extends it to the last usable LBA.
truncate -s 1921M template.img
sfdisk -d "$disk" | sed -E '/^(device|first-lba|last-lba):/d; s/^compact\.img[0-9]+[[:space:]]*:[[:space:]]*//; /name="rootfs"/s/size=[ ]*[0-9]+/size=1640415/' | sfdisk template.img
installDir=orm/gtx/install
dd if=template.img of="$installDir/gpt-head.bin" bs=512 count=34 status=none
dd if=template.img of="$installDir/gpt-tail.bin" bs=512 skip=$((1921*2048-33)) count=33 status=none
parts env "$installDir/env.txt"
cp "$src/emmc-layout.sfdisk" board/bootloader.img "$installDir/"
cp "$dtb" orm/gtx/gtx.dtb
cp "$menu"/bootmenu.{bin,scr} orm/gtx/menu-assets/
echo 'GTX ORM 1' > orm/gtx/orm-slot
sums() { (cd orm/gtx && sha256sum recovery.img gtx.dtb menu-assets/* install/* > SHA256SUMS); }
parts orm "$ramfs/orm.cpio.gz" orm/gtx
sums
makeFat internal-orm.fat 64M 32 GTXORM orm

writePart() { dd if="$2" of="$1" bs=1M seek="$3" conv=notrunc,sparse status=none; }
writePart "$disk" startup.fat 4
writePart "$disk" board/logo.img 644
writePart "$disk" internal-orm.fat 960
writePart "$disk" kernel.bin 1056
writePart "$disk" internal.ext4 1120
sfdisk --verify "$disk"
parts plan "$disk" "$installDir" install-plan.json
zip -q -6 openatv-gtxcombo-emmc-install.zip "$disk"
parts orm "$ramfs/orm.cpio.gz" orm/gtx install-plan.json
sums
makeFat usb-orm.fat 36M 16 GTXORM orm

mkdir standalone
cp -r board/windows/. standalone/
(cd standalone && sha256sum --strict -c SHA256SUMS)
cp -r orm/gtx standalone/
rm standalone/gtx/orm-slot
cp "$src/EMMC-INSTALL.txt" standalone/
makeFat rescue.fat 512M 32 GTXRESCUE standalone
truncate -s 513M recovery.img
printf 'label: dos\nlabel-id: 0x58545247\nunit: sectors\n\nstart=2048, size=1048576, type=c, bootable\n' | sfdisk recovery.img
writePart recovery.img rescue.fat 1
sfdisk --verify recovery.img
zip -q -6 "release/$name-recovery.zip" recovery.img

cp -r board/windows/. usbboot/
sed -i -e 's/GTXRESCUE/GTXBOOT/g' -e 's/<b>recovery.img<\/b>/the extracted <b>Enigma2 USB IMG<\/b>/g' \
    -e 's@Look for <b>Open Recovery Manager (ORM)</b> at the top left of the TV screen.@Choose the USB image in slot 1, or USB Recovery for maintenance.@g' usbboot/START-HERE.html
(cd usbboot && awk '{print $2}' SHA256SUMS | xargs sha256sum > sums.tmp && mv sums.tmp SHA256SUMS)
truncate -s 412M usbboot.fat
mkfs.vfat -F 32 -n GTXBOOT usbboot.fat
# Write the installer first, before any other FAT allocation.
mcopy -i usbboot.fat openatv-gtxcombo-emmc-install.zip ::/
mcopy -spi usbboot.fat usbboot/* ::/
fsck.fat -n usbboot.fat
available=$(mdir -i usbboot.fat ::/ | awk '/bytes free/ {gsub(/[^0-9]/,""); print}')
[[ $available =~ ^[0-9]+$ && $available -gt $((144*1048576+65536)) ]] || { echo "Insufficient FAT space for per-receiver backups" >&2; exit 1; }

usb="$name-usb-emmc.img"
truncate -s 2049M "$usb"
sfdisk "$usb" <<'MBR'
label: dos
unit: sectors

start=2048, size=843776, type=c, bootable
start=1050624, size=3145728, type=83
start=845824, size=73728, type=e
start=919552, size=131072, type=83
MBR
writePart "$usb" usbboot.fat 1
writePart "$usb" usb-orm.fat 413
writePart "$usb" kernel.bin 449
writePart "$usb" usb.ext4 513
parts marker "$usb" openatv-gtxcombo-emmc-install.zip
sfdisk --verify "$usb"
zip -q -6 "release/$name-usb-emmc.zip" "$usb"
for file in release/*.zip; do unzip -tq "$file"; done
# Publish only after all three archives pass verification.
(cd release && sha256sum "$name-"*.zip > "$name.sha256")
install -m 0644 release/*.zip "release/$name.sha256" "$output/"
