#!/bin/bash
set -eu
dir=$(cd -- "$(dirname -- "$0")" && pwd)
pkg=$(realpath -- "${1:?DEB path required}")
w=$(mktemp -d)
trap 'rm -rf -- "$w"' EXIT
dpkg-deb -x "$pkg" "$w/unpacked"
desktop-file-validate "$w/unpacked/usr/share/applications/codex-usage-monitor-desktop.desktop"
extra=()
# Optional: only a tree produced by dpkg-deb -x of the authenticated distro
# Qt binding packages. Do not run apt install as part of the test.
if [[ -n ${QT_BINDING_ROOT:-} ]]; then
 d=$(realpath "$QT_BINDING_ROOT")
 extra+=(--ro-bind "$d/usr/lib/python3/dist-packages" /usr/lib/python3/dist-packages --ro-bind "$d/usr/lib/x86_64-linux-gnu" /qtlibs --setenv LD_LIBRARY_PATH /qtlibs)
fi
timeout -k 5 50 bwrap --die-with-parent --unshare-net --unshare-pid --clearenv \
 --setenv PATH /usr/bin:/bin --setenv HOME /tmp/new-home --setenv XDG_RUNTIME_DIR /tmp/qt-runtime \
 --setenv XDG_DATA_HOME /tmp/data --setenv XDG_CONFIG_HOME /tmp/config --setenv LANG C.UTF-8 \
 --setenv QT_QPA_PLATFORM offscreen --setenv QT_QUICK_BACKEND software \
 --ro-bind /usr /usr "${extra[@]}" --ro-bind /etc/fonts /etc/fonts --symlink usr/lib /lib --symlink usr/lib64 /lib64 \
 --symlink usr/bin /bin --ro-bind "$w/unpacked" /package --ro-bind "$dir/../tests/smoke.py" /test.py \
 --proc /proc --dev /dev --tmpfs /tmp --chdir /tmp /usr/bin/python3 -BEs /test.py

