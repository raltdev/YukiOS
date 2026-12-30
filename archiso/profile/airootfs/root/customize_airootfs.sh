#!/bin/bash
# Run by mkarchiso inside the airootfs chroot; a non-zero exit aborts the ISO build.
set -euo pipefail

# The calamares package ships its own module configs, so ours cannot be in the overlay before it is installed
cp /usr/share/yukios/calamares-modules/*.conf /etc/calamares/modules/

libs=$(ldd /usr/bin/calamares /usr/lib/libcalamares*.so /usr/lib/calamares/modules/*/*.so)
if grep "not found" <<<"$libs"; then
    echo "ERROR: calamares has unresolved libraries, the installer would not start." >&2
    exit 1
fi
