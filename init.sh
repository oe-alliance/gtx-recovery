#!/bin/sh
export PATH=/bin:/sbin:/usr/bin:/usr/sbin
export LC_ALL=C
export TZ=UTC0
export SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt
export PYTHONDONTWRITEBYTECODE=1
/bin/busybox mount -t devtmpfs devtmpfs /dev
exec </dev/ttyS0 >/dev/ttyS0 2>&1
/bin/busybox mount -t proc proc /proc
/bin/busybox mount -t sysfs sysfs /sys
for vt in /sys/class/vtconsole/vtcon*; do
    case "$(cat "$vt/name" 2>/dev/null)" in
        *"frame buffer"*) echo 0 > "$vt/bind" ;;
    esac
done
mount -t tmpfs -o mode=0755 tmpfs /run
mount -t tmpfs -o mode=1777 tmpfs /tmp
hostname gtx-recovery
/sbin/gtx-rescue-network start >/run/network.log 2>&1 &
# LVGL uses fb0. Let the fbdev driver select its own DRM buffer and current page.
(
    while [ ! -e /run/orm-frame-ready ]; do sleep .1; done
    pan=/sys/class/graphics/fb0/pan
    until /usr/sbin/gtx-hdmimode --start && read -r page < "$pan" && echo "$page" > "$pan"; do
        sleep 1
    done
    echo "ORM framebuffer active on HDMI"
) >/run/hdmi.log 2>&1 &
echo "GTX Recovery | Linux $(uname -r) | gtx-recovery status"
(
    modprobe meson-ir && modprobe ir-nec-decoder || exit 1
    for n in $(seq 1 50); do
        [ -d /sys/class/rc/rc0 ] && break
        sleep .1
    done
    /usr/bin/ir-keytable -s rc0 -c -p nec -w /etc/rc_keymaps/gtxcombo.toml
) >/run/ir.log 2>&1 &
(
    while :; do /usr/bin/gtx-recovery menu; sleep 2; done
) >>/run/menu.log 2>&1 &
while :; do
    /usr/bin/setsid -c /bin/sh -i </dev/ttyS0 >/dev/ttyS0 2>&1
    sleep 1
done
