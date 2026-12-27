# Host tools

Ten scripts, all plain Python 3, no packages to install. They talk to the port
through `sheng_cdc_port.py`, which resolves the device by USB serial number
through the USB parent identity in ioreg rather than by a `usbmodem` name that
changes when the device re-enumerates.

## Capture

| Script | Purpose |
| --- | --- |
| `collect-sheng-cdc.py` | opens the port, waits for the node, records bytes with arrival times, writes `cdc.log` `cdc.stamps` `cdc.events` `capture.json`, reconnects when the node returns |
| `analyze-sheng-cdc.py` | reads a capture and reports generation time against arrival time. It reads the device's own clock base first and only calls an interval a backlog when the ratio exceeds 1.2, so arrival time is never used as generation time |
| `symbolize-sheng-cdc.py` | resolves unslid kernel addresses in a capture to symbols |
| `sheng_cdc_port.py` | the shared port resolver and reader, not a command |

## Control

| Script | Purpose |
| --- | --- |
| `cdc-control.py` | sends one frame and checks the reply: `ping`, `status`, `hello`, `reboot-fastboot --allow-reboot`. `--list` shows the verbs |
| `cdc-reboot-test.py` | the end-to-end acceptance run: optionally flash or boot an image, capture, PING every 15 s, wait for the log to go quiet, send REBOOT-FASTBOOT, then poll fastboot |

`cdc-reboot-test.py` records every byte the port delivered, including the windows
`hello()` and `request()` read for themselves, so its log contains the control
replies and ends with the acknowledgement of the reset it asked for.

## Build

| Script | Purpose |
| --- | --- |
| `build-sheng-usb-debug.py` | stages the pinned module, applies the board adaptations with an assertion per edit, compiles the five transport units against the kernel's own `pe_kprintf.o` compile record, and writes a report |

## Self-checks

All three run without a tablet. The first two need no build tree at all.

| Script | Checks |
| --- | --- |
| `check-sheng-cdc-tools-host.py` | capture, stamps, identity, verdicts, and that the panel still names the nine phases in enum order (28 checks) |
| `check-sheng-cdc-control-host.py` | builds the frames the Python tool sends, feeds them to the header's own C parser, and confirms both sides agree (15 checks). Needs a staged `QcomUsbControl.h` |
| `check-sheng-console-mirror-host.py` | extracts the line assembler and kprintf mirror from a generated transport and runs the harness in `package/usb-debug/tests` (9 checks) |

Run them all with:

    ./tools/verify.sh

There is a fourth, larger test suite that belongs to the transport itself:
`drivers/QcomXnuUsbDebug/tests/check.py` (28 checks) and `tests/check_xnu.py`. They
test the vendored module, so they run unchanged from `drivers/QcomXnuUsbDebug`.
