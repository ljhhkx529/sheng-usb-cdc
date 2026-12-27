# The control channel

A line protocol on the same CDC data stream as the console text. It exists so a
host can ask the machine what it thinks, and so a wedged run can be ended without
touching the tablet. Off unless the boot entry passes `cdc-control=1`.

## Frames

    request   SXNU1 <16 hex session> <8 hex seq> <VERB> <8 hex crc>\n
    reply     SXNU1R <16 hex session> <8 hex seq> <VERB> <OK|ERR> [text] <8 hex crc>\n

The CRC is CRC-32/IEEE over every byte before the space that precedes it. A reply
is accepted only when the CRC, the session, the sequence number, the verb and the
status all match what was asked for, so a stale line from the log stream can never
be counted as an answer.

## Verbs

| Verb | Needs | Answers |
| --- | --- | --- |
| HELLO | `cdc-control=1` | the session and the last sequence the device committed |
| PING | `cdc-control=1` | queue depths and a poll count, so liveness is measurable |
| STATUS | `cdc-control=1` | the transport's own status word |
| REBOOT | `cdc-control=1` | an ordinary reset through the platform halt hook |
| REBOOT-FASTBOOT | `cdc-control=1` and `cdc-control-reboot=1` | queued, then the board's reset into fastboot |
| SCREENSHOT, SHOTNEXT | `cdc-control=1` | a panel framebuffer, hex encoded |

## What real replies look like

From `evidence/reboot-ctl2/cdc.log`, which holds the frames as they crossed the
wire:

    SXNU1R 9783ec732c514d91 00000000 HELLO OK session=9783ec732c514d91 last_seq=00000000 control=1 72ad818c
    SXNU1R 9783ec732c514d91 00000001 PING OK rx=46 rxo=0 tx=0 poll=1649 7913d4ca
    SXNU1R 9783ec732c514d91 00000002 STATUS OK usb=5 er=0 rx=48 rxo=0 tx=0 bp=0 bo=0 poll=2002 ev=1 gen=1 rej=0 25296455
    SXNU1R 9783ec732c514d91 00000003 REBOOT-FASTBOOT OK state=queued 6c4a0584

`usb=5` is the phase: 5 is ACTIVE. The channel only answers once the transport
has reached ACTIVE, so a reply is itself evidence that the hardware came up.

## STATUS fields

| Field | Meaning |
| --- | --- |
| `usb=` | phase, as the table in `architecture.md` |
| `er=` | the error code the transport last set |
| `rx=`, `rxo=` | bytes pending in the receive path, and receive overflows |
| `tx=` | bytes still in the transmit FIFO |
| `bp=`, `bo=` | bytes pending in the log ring, and ring overflows |
| `poll=` | passes the worker has made |
| `ev=` | events the last pass saw |
| `gen=` | receive generation, bumped by a re-enumeration |
| `rej=` | frames refused: bad CRC, wrong session, repeated sequence |

## Sequence rules

- A session is adopted from the first HELLO; the host then uses `last_seq + 1`.
- A repeated sequence number is refused, so a replayed frame cannot reset twice.
- A frame for another session is refused.
- A corrupted CRC is refused.
- A read verb with no answer may be repeated: a fresh HELLO reports `last_seq`, so
  the host resynchronises instead of repeating a number the device already saw.
- A reset verb is never retried automatically.

## Refusals

    SXNU1R <session> <seq> REBOOT-FASTBOOT ERR state=disabled <crc>
    SXNU1R <session> <seq> REBOOT-FASTBOOT ERR state=busy <crc>
    SXNU1R <session> <seq> REBOOT ERR state=nohook <crc>

`disabled` means the boot entry did not allow the verb. `busy` means one was
already queued or taken. `nohook` means the platform halt hook could not be
installed, which is a separate, weaker path than REBOOT-FASTBOOT.

If the board's reset is refused after the verb was accepted, the device answers
again on the same sequence:

    SXNU1R <session> <seq> REBOOT-FASTBOOT ERR state=reboot result=<n> <crc>

The host tool exits 4 on that, and does not retry.

## Why the reset drains first

`REBOOT-FASTBOOT` writes its acknowledgement into the FIFO, waits for the FIFO to
drain (bounded, 2 s), and only then resets. Without that wait the restart tears
the link down with the answer still queued, and the host cannot tell an accepted
reset from a dropped one. Every accepted run in `evidence/` ends with the
acknowledgement as the last line of the log, which is what that wait is for.
