# Architecture

## The shape of it

    kernel printf / checkpoint
            |
            v
     4 MiB static ring  <-- every CPU, no locks, no allocation
            |
            v  (one worker thread, bound to the boot CPU)
      DWC3 device core  --->  CDC-ACM data + control endpoints
            |                          |
            |                          v
      panel summary            host: /dev/cu.usbmodem*
            |
            v
      SMMUv2 private domain, SID 0x40

Three properties make this usable on a board this early in its life:

1. **Nothing on the print path allocates or blocks.** Producers append bytes to a
   static ring with a fixed-size backlog; the worker is the only consumer.
2. **One owner.** The transport claims the USB block and the board's native USB
   driver stands down. There is no arbitration at runtime to get wrong.
3. **The worker says so itself.** The heartbeat line is written by the worker,
   not by a timer, so its absence means the worker stopped - not that the log
   stopped.

## Phases

The transport is a state machine, and the panel prints its name. The order is the
enum order, and it is not alphabetical:

| Value | Name | Meaning |
| --- | --- | --- |
| 0 | NOT_INIT | nothing has run |
| 1 | DISABLED | the boot did not ask for the console |
| 2 | INSPECT | reading the state the bootloader left behind |
| 3 | WAIT_PWR | the domain is collapsed; a board thread was asked to power it |
| 4 | PREPARING | power is there, the controller is being brought up |
| 5 | ACTIVE | enumerating, and the only phase that serves control frames |
| 6 | REFUSED | the inherited state does not belong to us (phase 5, err 6 = QusbPowerDomainOff) |
| 7 | IO_FAILED | a register access failed |
| 8 | STOPPED | the console was shut down deliberately |

INSPECT and WAIT_PWR were added for slot boots: a flashed boot finds the USB GDSC
collapsed, and without those two states the failure looked like a refusal.

## Power ownership

A slot boot is the hard case. The bootloader leaves the USB power domain off, and
the branch clocks only come up from a context that may sleep. The kernel's early
path cannot, and no driver has probed yet.

So the transport does not power the block. It parks in WAIT_PWR and publishes
exactly one request:

1. `qcom_usb_debug_board_request()` returns what the board thread should do.
2. A board thread - an ordinary IOKit thread, three seconds after start - reads
   that request and runs the board's own sequence once: power rails, both GDSCs,
   the reset pulse, the two root clock generators, the five branch clocks.
3. It publishes READY or FAILED with a stage number.
4. The transport's worker consumes the answer and retries its own init from a
   context that can sleep.

The transport never calls the full `bringUp()` with `smmuIdentity()`, never
bypasses the SMMU globally, and never resumes the board sequence itself. If the
board says failed, the stage number in `stg=` says where.

This split exists because of a measured failure: with the transport powering the
domain itself, the branch clocks came up and the domain collapsed again inside a
second, because the vote was not held by anything that could keep it.

## The worker

    QCOM USB WORKER active cpu=0 boot=0 period_ms=5 buffer=4194304

The worker binds `cpu_to_processor(boot_cpu_id)`, blocks once so the migration
actually completes, verifies which CPU it is on, and only then touches hardware.
On a wrong CPU it publishes the reason and stops rather than poking registers
from a core that may not own the mapping. The panel shows that hand-off as
`wk st= cpu=<before>/<after> tick= busy= poll=`.

Every pass: pump the endpoints, service control frames if the channel is on,
re-check the heartbeat deadline. Five milliseconds, so a heartbeat is late by
milliseconds, not seconds.

## DMA and the SMMU

The core does not use the boot firmware's stream mapping. It builds a private
SMMUv2 translated domain at stream ID 0x40, maps the ring and the endpoint
buffers into it, and reports the result as `smmu dom= bank= slot= asid= lease=`.
A lease means the mapping came from the bootloader and was adopted rather than
created. The screen prints both, because adopted and created fail differently.

## The console mirror

While the boot screen is up it replaces the character sink, so `_cnputc` never
sees those bytes. `boot_progress_putc` therefore mirrors them into the transport
itself, before taking the display lock: a busy screen must not be able to lose a
log line. One line assembler serves both producers, so a kprintf landing inside a
checkpoint line is still one line, and the counters `mll=` (lost) and `mrt=`
(retried) say when it could not place one.

## The panel

A window under the touch pad, ten rows by seventy-two columns, drawn only on a
debug boot. It is the same summary the console prints, wrapped at the spaces that
summary already breaks on, repainted on a state or text change at most once a
second plus one repair pass in sixteen. Three things live there that the console
cannot give you: the state of a boot whose USB never enumerated at all, the
branch clock that did not come up with the value written and the value read back,
and a live read of the power domain so an inherited snapshot is never mistaken
for the current state.
