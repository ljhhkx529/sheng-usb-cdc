# Boot arguments

All of these are read with `PE_parse_boot_argn`, so they go in the boot entry's
argument list. A boot that passes none of them is an ordinary boot and keeps the
native USB path.

## The switches

| Argument | Default | Effect |
| --- | --- | --- |
| `qcom-usb-debug=1` | off | Starts the transport at `PE_init_kprintf` and makes the board's native USB driver stand down. Without it nothing else here exists |
| `cdc-cold-bringup=1` | off | Lets the transport park in WAIT_PWR and ask the board thread to power a collapsed domain. Without it a slot boot refuses at phase 3 instead of trying |
| `cdc-heartbeat=1` | off | One `[hb]` line per second, written by the worker |
| `cdc-control=1` | off | Serves HELLO, PING and STATUS. Off by default so a console cannot be driven by a stray byte stream |
| `cdc-control-reboot=1` | off | Additionally accepts REBOOT-FASTBOOT. Separate from `cdc-control` because a typo in a capture script must not be able to reset a machine |
| `qcom-usb-diag=1` | off | Verbose per-step diagnostics from the transport |

## What a real entry looks like

The recovery entry used for every capture in `evidence/` carries, among its
display and CPU arguments:

    qcom-usb-debug=1 cdc-cold-bringup=1 usb=0 dp=0 charge-auth=0
    cdc-heartbeat=1 cdc-control=1 cdc-control-reboot=1 recovery-watchdog=300

`usb=0` is belt and braces: the transport already refuses the native driver, but
`usb=0` keeps it from even trying. `dp=0` and `charge-auth=0` stand the other two
paths that would touch the same block down as well.

## recovery-watchdog is not part of this console

`recovery-watchdog=<seconds>` belongs to the board, not to the transport: it
writes the bootloader's reboot-reason cell and issues PSCI SYSTEM_RESET that long
after the kernel starts, whatever the machine is doing. It is mentioned here
because it interacts with REBOOT-FASTBOOT in two ways worth knowing:

- It bounds every capture. A run longer than the deadline records silence, not a
  failure.
- A successful REBOOT-FASTBOOT disarms the inherited hypervisor watchdog before
  resetting, so the tablet stays in fastboot instead of being dragged back out by
  a watchdog that outlived the boot.

The 300 s value is a capture window, not a retry knob.

## The heartbeat line

    [hb] t=319.534 tn=319534 tick=51685 beat=292 cpu=0 poll=52937 step=5 dtr=1 cfg=1 pnd=0 tx=0 ovf=258 ctn=258 mll=0 mrt=5 ip=1 io=0

| Field | Meaning |
| --- | --- |
| `t`, `tn` | device time in seconds and microseconds since the worker started |
| `tick` | its raw counter, so a host clock disagreement is visible |
| `beat` | heartbeat sequence |
| `cpu` | the CPU the worker is actually on |
| `poll`, `step` | passes made, and the period in milliseconds |
| `dtr`, `cfg` | the host has opened the port, the device is configured |
| `pnd`, `tx` | bytes waiting in the ring and in the transmit FIFO |
| `ovf`, `ctn` | bytes dropped, and producer contention |
| `mll`, `mrt` | lines the assembler lost, and appends it retried |
| `ip`, `io` | interrupt passes, I/O failures |
