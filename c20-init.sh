#!/bin/sh
export PATH=/sbin:/bin:/usr/sbin:/usr/bin LC_ALL=C PYTHONDONTWRITEBYTECODE=1 TZ=UTC0
[ -b /dev/mmcblk0 ] || mount -t devtmpfs devtmpfs /dev
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t tmpfs -o mode=0755 tmpfs /run
mount -t tmpfs -o mode=1777 tmpfs /tmp
mount -o remount,ro /
/sbin/gtx-rescue-network start gtcombo-recovery >/run/network.log 2>&1 &
for vt in /sys/class/vtconsole/vtcon*; do
    case "$(cat "$vt/name" 2>/dev/null)" in *"frame buffer"*) echo 0 > "$vt/bind";; esac
done
(
    until [ -e /run/orm-frame-ready ]; do sleep .1; done
    pan=/sys/class/graphics/fb0/pan
    until /usr/sbin/gtx-hdmimode --start && read -r page < "$pan" && echo "$page" > "$pan"; do sleep 1; done
) >/run/hdmi.log 2>&1 &
(
    modprobe meson-ir || exit 1
    while :; do
        for event in /sys/class/rc/rc*/input*/event*; do
            [ -c "/dev/input/${event##*/}" ] || continue
            [ "$(cat "${event%/*}/name")" = meson-ir ] || continue
            exec /usr/sbin/gtx-ir-keymap "$event"
        done
        sleep .2
    done
) >/run/ir.log 2>&1 &
modprobe usb-storage 2>/dev/null || :
modprobe sd_mod 2>/dev/null || :
modprobe exfat 2>/dev/null || :
while :; do
    /usr/bin/python3 /usr/lib/gtcombo-orm/c20recovery.py >>/run/menu.log 2>&1
    sleep 2
done
