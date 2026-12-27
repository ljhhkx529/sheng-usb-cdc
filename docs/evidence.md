# Evidence

Everything here was measured on a sheng tablet (SM8550, 12 GiB, bootloader serial
c9250ffb). Nothing is inferred from a model or a simulation.

## The image

| Item | Value |
| --- | --- |
| Kernel | xnu-12377.121.6, macOS 27.3 build 26C5035r |
| Kernel sha256 | `8c4c78fb49de600c8e1c567bff1057f5dddeb868103313faae0b67356e34f8b0` |
| Boot image sha256 | `2cc59b6a97c60e10fc2653345a16dbdf013934ccc633f24560f6b177b6e24b7d` |
| Transport | QcomXnuUsbDebug 83be5782ad72, unmodified, board adaptations applied at build time |
| Generated transport | `reference/generated/QcomXnuUsbDebug.c`, sha256 `56d31d1d28e6d6e225f9816ec0ebcab30345d546ecff3f356da3d6824d8831a0` |

## The five captures

| Run | Capture | Bytes | sha256 (first 16) | What it shows |
| --- | --- | --- | --- | --- |
| `reboot-ctl1` | 1214 lines | 57639 | `d4bf1af1c06b85a2` | first end-to-end reset |
| `reboot-ctl2` | 2043 lines | 89286 | `08483ce160db7ee7` | the same, byte exact, with the frames on the wire |
| `reboot-ctl3` | 2277 lines | 109111 | `173d65566cc5b9dd` | the shipped acceptance script, unchanged |
| `slotboot-f11` | 2400 lines | 123610 | `54592a634463a2ec` | first slot boot that enumerates |
| `slotboot-f12` | 2540 lines | 138373 | `10d44eaae433b8fe` | the PID 1 failure it was built to find |

Each directory holds `cdc.log` (the byte-exact port stream), the arrival stamps,
the open and close events, and the run's own log.

## REBOOT-FASTBOOT, three times

All three were `fastboot boot` (RAM boot) of the image above, so no partition was
written.

| Run | Reply | Port gone | fastboot listed | Notes |
| --- | --- | --- | --- | --- |
| ctl1 | `OK state=queued` | +0.1 s | +5.3 s | HELLO, PING and STATUS answered first |
| ctl2 | `OK state=queued` | +0.11 s | +5.24 s | 5 control replies in the log, the last one the acknowledgement |
| ctl3 | `OK state=queued` | at once | +5.14 s | 7 PINGs, log quiet 78.4 s before the verb |

What ctl3 did, in its own timeline:

    +1.919 s   fastboot boot issued
    +29.214 s  /dev/cu.usbmodem2101 appears
    +34.711 s  first HELLO gets no answer inside its window
    +35.212 s  the latched asynchronous HELLO arrives and the session is adopted
    +53.820 s  PING 1 ... +142.270 s  PING 7, all OK
    +154.843 s capture window ends, 109036 bytes, log quiet for 78.4 s
    +154.959 s REBOOT-FASTBOOT -> OK state=queued
    +160.102 s fastboot lists c9250ffb

After the ctl2 run the board was still in fastboot 312 s after that boot started,
and after ctl3 it was still there at 317 s. Both boots had armed a 300 s platform
deadline, so the verb also disarmed the inherited watchdog: it does not merely
reset, it leaves the tablet where it put it.

The last line of a successful run is the acknowledgement, not a log line. That is
the bounded FIFO drain in front of the reset doing its job.

## Slot boot

`slotboot-f11` is the first flashed boot that enumerated: the port appears about
80 s after the reboot, and the capture holds 2400 lines from a single kernel
start. That is much later than a RAM boot, and it is why the console is worth
having: a boot that takes 80 s to say anything is a boot that looks dead.

`slotboot-f12` is the run that found the real failure:

    t=6 s     launchd spawns /sbin/mount as pid 2 and blocks in wait4
    t=39 s    mount-phase-1 exited due to SIGABRT
    t=39 s    launchd: Boot task failed: mount-phase-1 - exited due to SIGABRT
    t=39 s    launchd: Panicking in 3 seconds
    t=39 s    reboot(opt=0xc00, ...)  --  RB_PANIC | RB_QUICK
    t=39 s    kernel: kd enter h=c00 stg=0
    ...       and nothing after it: no kd force, no kd panic, no host_reboot

The machine did not reset from that panic, and it did not return to userland
either: 292 heartbeats follow, up to t=319.5 s, with pid 1 parked inside
`panic_kernel`. None of this was visible before the console existed.

## Host checks

Run on the host, no tablet attached:

| Check | Result |
| --- | --- |
| `check-sheng-cdc-tools-host.py` | PASS, 28 checks |
| `check-sheng-cdc-control-host.py` | PASS, 15 checks |
| `check-sheng-console-mirror-host.py` | PASS, 9 checks |
| `drivers/QcomXnuUsbDebug/tests/check.py` | PASS, 28 checks (the vendored module's own suite) |

## What is not proven

Being explicit about this is the point of the section:

1. **The panel window was never photographed.** Its content is verified by the
   generated-text assertions and by the phase-order check, not by a picture of
   the screen.
2. **Every reset run was a RAM boot.** REBOOT-FASTBOOT has not been exercised on a
   slot boot, because a slot boot was still being stabilised. What is proven is
   the verb, the drain and the reset; what is not is the same sequence after a
   flash.
3. **One board.** SM8550 on this tablet only. The transport is ported by its own
   documentation to other SoCs, but nothing here was tested on another one.
4. **The 300 s deadline is a platform thread call**, not part of this console. It
   ends a wedged run, and a panic does not run it. The instant it fires is known
   only to within one one-second heartbeat.
5. **Cold start covers the USB GDSC only.** The PHY, the repeater and the rails
   are the board thread's business, and a failure there reports a stage number,
   not a diagnosis.
6. **A refused reset is not retried**, by design. A host that wants another
   attempt has to ask again.
7. **The capture window is bounded by the deadline.** A run longer than the
   deadline records silence rather than a verdict.
