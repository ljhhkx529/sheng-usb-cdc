# Integration

How this was put together on the board, so it can be put together again. The
board's build system is not part of this repository; what is here is everything
that has to go into it.

## What goes where

| Piece | Destination |
| --- | --- |
| `drivers/QcomXnuUsbDebug/` | the board tree's `drivers/`, as a pinned submodule. Never edited |
| `patches/xnu-12377/sheng-usb-cdc-debug.patch` | the board's XNU patch series |
| `scripts/build-sheng-usb-debug.py` | the board tree's `scripts/` |
| `scripts/` host tools | the board tree's `scripts/`, or keep them here |
| `package/usb-debug/ShengUsbDebug.h` | the board's device package |
| `package/usb-debug/BootProgress-cdc.c` | the CDC regions of the panel, to be merged into the board's `package/BootProgress.c` |
| `package/usb-debug/tests/console_mirror_test.c` | the board's device package |

## 1. The kernel patch

617 lines, 8 files, every hunk inside `#ifdef XNU_QCOM_USB_DEBUG`, so a build with
the switch off compiles the untouched code.

| File | Hunks | What it adds |
| --- | --- | --- |
| `pexpert/arm/pe_kprintf.c` | 6 | the console sink: bytes go to the transport instead of, or beside, the firmware console |
| `osfmk/kern/printf.c` | 3 | the same at the `printf` layer, so early output is not lost before the sink exists |
| `osfmk/kern/debug.c` | 5 | panic entry and drain: publish the held partial line instead of dropping it, then try to drain for a bounded two seconds |
| `osfmk/console/serial_console.c` | 2 | the serial console path, so a firmware console swap does not silence the transport |
| `osfmk/console/serial_general.c` | 2 | the same for the general serial layer |
| `osfmk/kern/sched_prim.c` | 4 | the worker's blocking primitive and the checkpoint that survives a scheduler lock |
| `osfmk/kern/startup.c` | 1 | the point where the worker may start |
| `bsd/kern/bsd_init.c` | 3 | early init, plus the checkpoint writer that carries a stage to both the console and the panel |

The patch is written so the transport is optional at link time: every call is a
weak import, and a kernel built with the switch off has no reference at all.

## 2. The build switch

`CONFIG_XNU_NATIVE_USB_DEBUG=y` in the board's kernel configuration. It does two
things:

1. compiles the patch's guarded hunks;
2. force-loads `libQcomXnuUsbDebug.a` into the kernel - and only outside the
bootstrap pass, because a kext loaded during bootstrap cannot call back into the
symbols this archive imports.

## 3. The adaptation layer

`scripts/build-sheng-usb-debug.py` is what turns the vendored module into the
board's transport. It runs inside an assembled kernel tree, and it:

1. copies the pinned module to `build/sheng-usb-debug/src` and verifies the commit;
2. applies the board profile and the adaptations by exact string replacement,
   asserting that each anchor matched exactly once - a silent no-op is the failure
   mode this avoids;
3. compiles the five units (`kernel/QcomXnuUsbDebug.c`, `kernel/QcomUsbScreenshot.c`,
   `usb/Dwc3.c`, `soc/QcomUsbQualify.c`, `soc/QcomUsbDmaDomain.c`) with the real
   compile record of the kernel's own `pexpert/pe_kprintf.o`, so the archive
   matches its ARM64e, 16 KiB page and SDK flags instead of guessed ones;
4. writes a report with per-unit warnings.

The adaptations are the board-specific part: the boot CPU symbol, the SMC reset
conduit, the owner predicates, the panel summary, the live register read, the
one-line console mirror, the fastboot verb, and the cached DWC3 snapshot.

## 4. Board-side pieces

The transport expects a small number of symbols from the board:

| Symbol | Provided by | Used for |
| --- | --- | --- |
| `native_usb_stats[54]` | the board's USB driver | so the panel can say whether that driver ran on this boot |
| `boot_reset_bootloader(text, cap)` | the board's reset package | write the bootloader's reboot-reason cell, then PSCI SYSTEM_RESET |
| `boot_reset_watchdog_disable()` | the board's reset package | disarm the inherited hypervisor watchdog before resetting into fastboot |

And it publishes these for the board:

| Symbol | Used by |
| --- | --- |
| `qcom_usb_debug_claimed()` | every native path that would otherwise touch the USB block |
| `qcom_usb_debug_describe(text, cap)` | the panel |
| `qcom_usb_debug_screen_state()` | the panel's phase name and colour |
| `qcom_usb_debug_board_request()`, `qcom_usb_debug_board_publish()` | the board thread that powers a collapsed domain |

The board thread that powers the domain is an ordinary IOKit thread started from
the board's probe entry: it waits three seconds, asks for a request up to a
hundred times at fifty millisecond intervals, runs the board's own power
sequence once, and publishes the answer with its stage. It never resumes itself.

## 5. The panel

Merge the five regions from `package/usb-debug/BootProgress-cdc.c` into the board's
`package/BootProgress.c`: the weak imports, rows 12 to 15, the console mirror and
the checkpoint writer, the window under the touch pad, and the one call site in
the overlay pass. The extract carries the source line numbers it came from.

`scripts/check-sheng-cdc-tools-host.py` compares the panel's phase table against
the transport's enum, so a phase added to the transport fails the check instead of
painting the wrong name on a boot screen.

## 6. The boot entry

Pass the switches from `docs/boot-arguments.md`. Minimum for a console that can be
driven:

    qcom-usb-debug=1 cdc-heartbeat=1 cdc-control=1 cdc-control-reboot=1

Add `cdc-cold-bringup=1` for a slot boot, where the domain starts collapsed.

## 7. Order of operations

This is the sequence a boot actually takes, and the reason the phases exist:

1. `PE_init_kprintf` calls `qcom_usb_debug_init()`. Output is buffered from here on.
2. The transport inspects what the bootloader left. A foreign or unhealthy state is
   refused (phase 6, error 6) rather than taken over.
3. If the domain is collapsed and `cdc-cold-bringup=1`, it parks in WAIT_PWR and
   publishes one request.
4. The board thread powers the block and publishes READY with a stage.
5. The worker consumes the answer, retries init from a sleeping context, brings up
   the PHY and the endpoints, and reaches ACTIVE.
6. The control channel starts, and only now does it answer frames.
7. The panel and the console carry the same summary from then on.

## Checklist

- [ ] kernel configuration has `CONFIG_XNU_NATIVE_USB_DEBUG=y`
- [ ] patch applies to the xnu-12377.121.6 tree with no fuzz
- [ ] the module is at 83be5782ad72 and unmodified
- [ ] `build-sheng-usb-debug.py` reports every assertion satisfied
- [ ] the archive is force-loaded outside the bootstrap pass only
- [ ] the board provides `native_usb_stats`, `boot_reset_bootloader`,
      `boot_reset_watchdog_disable`
- [ ] the native USB driver consults `qcom_usb_debug_claimed()` before it starts
- [ ] the boot entry passes `qcom-usb-debug=1`
- [ ] `./tools/verify.sh` passes on the host
