#!/bin/sh
# DHCP and NTP for the external Ethernet jack. All configuration is in RAM.
export PATH=/bin:/sbin:/usr/bin:/usr/sbin
state=/run/gtx-network
mkdir -p "$state" || exit 1

case "$1" in
    step|stratum|periodic)
        if [ "${stratum:-16}" -lt 16 ] && [ "$(date -u +%s)" -gt 1577836800 ]; then
            date -u '+%Y-%m-%d %H:%M UTC' > "$state/synchronised"
        fi
        ;;
    deconfig)
        ifconfig "$interface" 0.0.0.0 up
        if [ -f "$state/ntp.pid" ]; then
            kill "$(cat "$state/ntp.pid")" 2>/dev/null || :
            rm -f "$state/ntp.pid"
        fi
        rm -f "$state/lease"
        ;;
    bound|renew)
        set -f
        ifconfig "$interface" "$ip" netmask "${subnet:-255.255.255.0}" up || exit 1
        set -- $router
        [ -z "$1" ] || ip route replace default via "$1" dev "$interface" || exit 1
        # On the C20 read-only root, /etc/resolv.conf points into /run.
        resolver=$(readlink -f /etc/resolv.conf) || exit 1
        : > "$resolver.new" || exit 1
        for server in $dns; do printf 'nameserver %s\n' "$server" >> "$resolver.new"; done
        mv "$resolver.new" "$resolver" || exit 1
        printf '%s %s\n' "$interface" "$ip" > "$state/lease"
        peers="${ntpsrv:-time.cloudflare.com}"
        if [ -s "$state/ntp.pid" ] && kill -0 "$(cat "$state/ntp.pid")" 2>/dev/null; then
            [ "$(cat "$state/peers")" = "$peers" ] && exit 0
            kill "$(cat "$state/ntp.pid")" 2>/dev/null || :
        fi
        set --
        for peer in $peers; do set -- "$@" -p "$peer"; done
        printf '%s\n' "$peers" > "$state/peers"
        /bin/busybox ntpd -n -d -S /sbin/gtx-rescue-network "$@" </dev/null > "$state/ntp.log" 2>&1 &
        echo $! > "$state/ntp.pid"
        ;;
    start)
        ip link set lo up
        while :; do
            for path in /sys/class/net/eth*; do
                [ -e "$path/device" ] || continue
                case "${2:-gtx-recovery}:$(readlink -f "$path/device")" in
                    gtcombo-recovery:*|*:*/usb[0-9]*/*) ;;
                    *) continue ;;
                esac
                nic=${path##*/}
                ip link set "$nic" up || continue
                [ "$(cat "$path/carrier" 2>/dev/null)" = 1 ] || continue
                /bin/busybox udhcpc -f -i "$nic" -O ntpsrv -s /sbin/gtx-rescue-network -x "hostname:${2:-gtx-recovery}"
                break
            done
            sleep 2
        done
        ;;
esac
