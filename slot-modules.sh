#!/bin/sh
# Shared-kernel slots take their modules from slot 1, as in Dream Chkroot init.
# Copy into the selected image so an ordinary rootfs backup includes the modules.
set -eu
[ "$#" -eq 4 ]
data=$(readlink -f "$1")
slot=$2
version=$3
fingerprint=$4
case "$slot" in linuxrootfs[2-9]|linuxrootfs[12][0-9]|linuxrootfs3[0-2]) ;; *) exit 1;; esac
case "$version" in ''|*[!a-zA-Z0-9._+-]*|.*) exit 1;; esac
case "$fingerprint" in *[!0-9a-f]*|'') exit 1;; esac
[ "${#fingerprint}" -eq 64 ]
source=$(readlink -f "$data/linuxrootfs1/lib/modules")
guest=$(readlink -f "$data/$slot/lib")
case "$source" in "$data/linuxrootfs1/"*) ;; *) exit 1;; esac
case "$guest" in "$data/$slot/"*) ;; *) exit 1;; esac
[ -d "$source/$version" ] && [ -s "$source/$version/modules.dep" ]
[ -d "$guest" ] && [ ! -L "$guest/modules" ]
marker=$guest/.gtx-shared-kernel
if [ -f "$marker" ] && [ "$(cat "$marker")" = "$fingerprint" ] && [ -s "$guest/modules/$version/modules.dep" ]; then exit 0; fi
stage=$guest/.gtx-modules-new
old=$guest/.gtx-modules-old
# These two directories belong exclusively to this copy transaction.
[ ! -L "$stage" ] && [ ! -L "$old" ]
rm -rf "$stage"
mkdir "$stage"
cp -a "$source/." "$stage/"
sync
if [ -d "$guest/modules" ]; then
    rm -rf "$old"
    mv "$guest/modules" "$old"
fi
mv "$stage" "$guest/modules"
printf '%s\n' "$fingerprint" > "$marker.tmp"
mv "$marker.tmp" "$marker"
sync
rm -rf "$old"
