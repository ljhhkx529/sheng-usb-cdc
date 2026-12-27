#!/bin/sh
# Every host check that needs no tablet.
#
# The first check needs nothing but this repository. The second and third read
# the generated transport under reference/generated, so they check the code that
# was actually flashed; regenerate that directory with
# scripts/build-sheng-usb-debug.py inside a board build tree when the transport
# changes. They need clang, which macOS provides through xcrun.
set -u
HERE=$(cd "$(dirname "$0")/.." && pwd) || exit 1
cd "$HERE" || exit 1

generated=reference/generated
fail=0

show() {
    printf '\n== %s\n' "$1"
    shift
    "$@" || fail=1
}

show 'capture, stamps, identity, verdicts, panel phase order' \
    python3 scripts/check-sheng-cdc-tools-host.py

if [ -f "$generated/QcomUsbControl.h" ]; then
    show 'control wire, Python tool against the C parser' \
        python3 scripts/check-sheng-cdc-control-host.py --staged "$generated"
else
    printf '\n== control wire: skipped, %s/QcomUsbControl.h is missing\n' "$generated"
fi

if [ -f "$generated/QcomXnuUsbDebug.c" ]; then
    show 'console mirror and line assembler' \
        python3 scripts/check-sheng-console-mirror-host.py "$generated/QcomXnuUsbDebug.c"
else
    printf '\n== console mirror: skipped, %s/QcomXnuUsbDebug.c is missing\n' "$generated"
fi

rm -rf scripts/__pycache__

printf '\n'
if [ "$fail" -eq 0 ]; then
    echo 'PASS: every host check'
else
    echo 'FAIL: at least one host check'
fi
exit "$fail"
