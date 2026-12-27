# sheng USB CDC debug console

A serial console for the sheng tablet (Qualcomm SM8550, XNU kernel from macOS 27.3
build 26C5035r) that keeps working when everything else on the machine does not:
no display driver, no native USB stack, no userland. It is a freestanding DWC3
device core that owns the USB controller itself, runs from the kernel's
`printf` path, and appears on the host as an ordinary CDC-ACM serial port.

This repository is the whole of that implementation: the transport, the single
kernel patch it needs, the board adaptation layer, the host-side tools, and the
captures that prove what it does on hardware. The board's own build system is
not included.

## What it is for

On a platform this young the interesting failures happen before there is any way
to see them. A boot that stops in `launchd`, or one whose display never binds,
prints nothing to a screen nobody is reading. The console gives that boot a voice:

| Need | What this gives it |
| --- | --- |
| Read the earliest kernel output | `PE_kputc` and `boot_progress_stage` write into a 4 MiB static ring, so no allocation happens on the print path |
| See whether the machine is alive | one heartbeat line per second, written by the worker itself |
| Ask the machine questions | a CRC-checked control channel: HELLO, PING, STATUS |
| End a wedged run without touching the tablet | REBOOT-FASTBOOT, drained before the reset so the answer is on the wire first |
| Diagnose a failure from a photograph | the same summary on the panel, in a window under the touch pad |

## Layout

| Path | Contents |
| --- | --- |
| `drivers/QcomXnuUsbDebug/` | the transport, vendored **byte-identical** at 83be5782ad72 from QcomXnuUsbDebug, 46 files. Nothing in here is edited; the board's changes are applied by the adaptation layer instead |
| `patches/xnu-12377/sheng-usb-cdc-debug.patch` | the only kernel change: 8 files, hundreds of lines, all guarded by `XNU_QCOM_USB_DEBUG` |
| `scripts/build-sheng-usb-debug.py` | the adaptation layer. Stages the module, asserts every edit it makes, compiles the five units against the board's own `pe_kprintf.o` record |
| `package/usb-debug/` | the board-side headers: the single-owner switch, the SM8550 register map, the console mirror harness, and the extracted CDC regions of the panel |
| `reference/generated/` | the transport as it was generated and flashed for the kernel these captures come from. Reproducibility record, not a source of truth |
| `scripts/` | ten host tools: capture, analyse, control, reset, symbolise, and three self-checks |
| `evidence/` | three reset runs and two slot boots, byte exact |
| `docs/` | architecture, boot arguments, wire protocol, integration, tools, and evidence with its limits |

## Measured on hardware

Five captures, one image, no simulated results:

| Run | What happened |
| --- | --- |
| `evidence/reboot-ctl1` | REBOOT-FASTBOOT answered `OK state=queued`, the port went away 0.1 s later, fastboot listed the board 5.3 s after the verb |
| `evidence/reboot-ctl2` | the same, byte-exact log: 89286 bytes, 5 control replies, link gone in 0.11 s, fastboot at 5.24 s |
| `evidence/reboot-ctl3` | the shipped acceptance script, unchanged: 7 PINGs, quiet window, verb at 154.9 s, fastboot at 160.1 s. Still in fastboot 317 s later, past the 300 s deadline that boot had armed |
| `evidence/slotboot-f11` | first slot boot that enumerates: the port appears about 80 s after the reboot, 2400 lines from one kernel start |
| `evidence/slotboot-f12` | the failure it was built to find: PID 1 asks for a panic reboot at 39 s because its mount-phase-1 task aborted |

Details, hashes and the exact conditions are in `docs/evidence.md`.

## Quick start

Check the host tools without a tablet (all three run from this repository alone):

    python3 scripts/check-sheng-cdc-tools-host.py
    python3 scripts/check-sheng-cdc-control-host.py --staged reference/generated
    python3 scripts/check-sheng-console-mirror-host.py reference/generated/QcomXnuUsbDebug.c

Read a boot that is already running:

    python3 scripts/collect-sheng-cdc.py --output ~/Desktop/run --wait 120 --seconds 300
    python3 scripts/analyze-sheng-cdc.py ~/Desktop/run

Ask it a question, then end the run into fastboot:

    python3 scripts/cdc-control.py ping
    python3 scripts/cdc-control.py status
    python3 scripts/cdc-control.py reboot-fastboot --allow-reboot

The boot entry has to pass `qcom-usb-debug=1` for any of this to exist, and the
control verbs need `cdc-control=1` plus `cdc-control-reboot=1` for the reset.
See `docs/boot-arguments.md`.

## Provenance

| Item | Value |
| --- | --- |
| Transport | QcomXnuUsbDebug 83be5782ad7227d7d245862ce1ae3272cae14242, unmodified |
| Kernel | xnu-12377.121.6, macOS 27.3 26C5035r, kernel sha256 8c4c78fb49de600c8e1c567bff1057f5dddeb868103313faae0b67356e34f8b0 |
| Boot image | sha256 2cc59b6a97c60e10fc2653345a16dbdf013934ccc633f24560f6b177b6e24b7d |
| Device | sheng tablet, SM8550, 12 GiB, bootloader serial c9250ffb |

The transport keeps its own licence in `drivers/QcomXnuUsbDebug/usb/LICENSE.m1n1`;
everything written for this board is MIT, see `LICENSE`.
