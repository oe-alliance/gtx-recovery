# GTMedia GTX Combo recovery

The OE-Alliance GTX Combo recipes use this repository for the graphical recovery, slot initramfs and release image assembly. The graphical library uses the OpenRecoveryManager and LVGL revisions pinned by the recipe.

A normal Enigma2 image build produces the standalone Rufus recovery ZIP, a Rufus USB Enigma2 ZIP with a matching offline eMMC installer, and an ofgwrite ZIP containing `gtxcombo/kernel.bin` and `gtxcombo/rootfs.tar.bz2`. The standalone and USB recovery carry the installation plan for that build. Publish the recovery and its matching USB system together.

Slot 1 installs the shared raw kernel. Slots 2 through 8 use that kernel. The installer saves the receiver's factory data and asks for confirmation before replacing Android. Bootloader, splash and Windows setup files are supplied by the checksum-pinned C21 board archive.
