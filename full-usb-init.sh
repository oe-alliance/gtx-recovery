#!/bin/sh
export PATH=/bin:/sbin:/usr/bin:/usr/sbin

rescue() {
    echo "GTX USB: $1" >/dev/console
    while :; do /bin/busybox sh -i </dev/ttyS0 >/dev/ttyS0 2>&1; sleep 1; done
}

mount -t devtmpfs devtmpfs /dev || exit 1
mount -t proc proc /proc || rescue "proc"
mount -t sysfs sysfs /sys || rescue "sysfs"
# Keep UART available while suppressing the text console on the full-image OSD.
for vt in /sys/class/vtconsole/vtcon*; do
    case "$(cat "$vt/name" 2>/dev/null)" in *"frame buffer"*) echo 0 > "$vt/bind";; esac
done
mkdir -p /newroot
part=
slot=
requestedRoot=
internal=
set -f
for arg in $(cat /proc/cmdline); do
    case "$arg" in
        root=*) requestedRoot=${arg#root=} ;;
        gtx.emmc=1) internal=1 ;;
        rootsubdir=*) slot=${arg#rootsubdir=}
            case "$slot" in linuxrootfs[1-9]|linuxrootfs[12][0-9]|linuxrootfs3[0-2]) ;; *) rescue "Invalid USB slot";; esac ;;
    esac
done
set +f
matchRoot=$slot
case "$requestedRoot" in UUID=*|PARTUUID=*) matchRoot=1;; esac
for second in $(seq 1 60); do
    if [ "$internal" = 1 ]; then
        candidate=/dev/mmcblk0p10
        first=/dev/mmcblk0p1
        case "$slot" in linuxrootfs[1-9]|linuxrootfs[12][0-9]|linuxrootfs3[0-2]) ;; *) rescue "Invalid internal slot";; esac
        if [ -b "$candidate" ] && [ "$(blkid -s LABEL -o value "$candidate")" = GTXDATA ] &&
           [ "$(blkid -s LABEL -o value "$first")" = GTXSTARTUP ] &&
           [ "$requestedRoot" = "UUID=$(blkid -s UUID -o value "$candidate")" ]; then
            part=$candidate
            break
        fi
        sleep 1
        continue
    fi
    for candidate in /dev/sd*2; do
        [ -b "$candidate" ] || continue
        case "$(readlink -f "/sys/class/block/${candidate##*/}")" in */usb*/*) ;; *) continue ;; esac
        [ "$(blkid -s LABEL -o value "$candidate")" = GTX_OPENATV_USB ] || continue
        if [ -n "$matchRoot" ]; then
            case "$requestedRoot" in
                UUID=*) [ "$(blkid -s UUID -o value "$candidate")" = "${requestedRoot#UUID=}" ] || continue ;;
                PARTUUID=*) [ "$(blkid -s PARTUUID -o value "$candidate")" = "${requestedRoot#PARTUUID=}" ] || continue ;;
                LABEL=GTX_OPENATV_USB) ;;
                *) [ "$requestedRoot" = "$candidate" ] || continue ;;
            esac
        fi
        first=${candidate%2}1
        [ "$(blkid -s LABEL -o value "$first")" = GTXBOOT ] || continue
        part=$candidate
        break 2
    done
    sleep 1
done
[ -n "$part" ] || rescue "Enigma2 root filesystem unavailable"
if [ "$internal" = 1 ]; then kernel=/dev/mmcblk0p9; else kernel=${part%2}4; fi
[ -b "$kernel" ] && [ "$(cat "/sys/class/block/${kernel##*/}/size")" = 131072 ] || rescue "Shared kernel partition missing"
mkdir -p /slotdata
mount -t ext4 -o rw,noatime "$part" /slotdata || rescue "ext4"
if [ -z "$slot" ] && [ ! -x /slotdata/sbin/init.sysvinit ]; then slot=linuxrootfs1; fi
if [ -n "$slot" ]; then
    if [ ! -x "/slotdata/$slot/sbin/init.sysvinit" ] || [ ! -x "/slotdata/$slot/usr/bin/enigma2" ]; then
        echo "GTX USB: empty $slot, starting slot 1" >/dev/ttyS0
        slot=linuxrootfs1
    fi
    [ -d "/slotdata/$slot" ] && [ ! -L "/slotdata/$slot" ] || rescue "Missing $slot"
    if [ "$slot" != linuxrootfs1 ]; then
        fingerprint=$(dd if="$kernel" bs=2048 count=1 2>/dev/null | sha256sum | cut -d ' ' -f 1)
        /bin/sh /slot-modules.sh /slotdata "$slot" "$(uname -r)" "$fingerprint" || rescue "Shared kernel modules unavailable"
    fi
    mount -o bind "/slotdata/$slot" /newroot || rescue "Bind $slot"
    umount /slotdata || rescue "Unmount slot data"
else
    mount -o move /slotdata /newroot || rescue "Move root"
fi
[ -x /newroot/sbin/init.sysvinit ] && [ -x /newroot/usr/bin/enigma2 ] || rescue "OpenATV-Rootfs fehlt"
# Udev must not offer either partition of the running system as a recording disk.
mkdir -p /newroot/etc/udev/mount.ignorelist.d
printf '^%s$\n' "$first" "$part" > /newroot/etc/udev/mount.ignorelist.d/gtx-system
mount -t debugfs debugfs /sys/kernel/debug || :
for dir in dev proc sys; do
    mount -o move "/$dir" "/newroot/$dir" || exit 1
done
/bin/busybox chroot /newroot /usr/sbin/gtx-hdmimode --start >/newroot/dev/ttyS0 2>&1 || :
# The eMMC is still writable here: let slot 1 update the U-Boot in the env partition.
[ -x /newroot/usr/sbin/gtx-uboot-install ] && /bin/busybox chroot /newroot /usr/sbin/gtx-uboot-install >/newroot/dev/ttyS0 2>&1 || :
if [ "$internal" != 1 ] && [ -b /newroot/dev/mmcblk0 ]; then
    /bin/busybox chroot /newroot /usr/bin/python3 -c 'from fcntl import ioctl; from struct import pack; disk = open("/dev/mmcblk0", "rb"); ioctl(disk, 0x125d, pack("i", 1))' || exit 1
fi
echo "GTX OpenATV USB: $part -> /sbin/init" >/newroot/dev/ttyS0
exec /bin/busybox switch_root /newroot /sbin/init
