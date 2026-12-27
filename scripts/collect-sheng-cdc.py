#!/usr/bin/env python3
"""Capture the sheng CDC debug console into a byte-exact log.

The port is found by the USB serial number of the device, not by the node name:
macOS names the callout device after the interface (cu.usbmodem2101), so a glob
on the serial can never match. One reader at a time is enforced with TIOCEXCL.

Output directory:

  cdc.log      device bytes, in the order they arrived, nothing added
  cdc.stamps   "<epoch-ms> <bytes> <generation>" per read: the arrival time of
               exactly those bytes, so a decoder can map a byte offset to a time
  cdc.events   "<epoch-ms> <event> <generation> <detail>": open, close, gone,
               reclaimed, never-enumerated. Never interleaved with cdc.log
  capture.json totals, generations, and how the run ended

The run reports which of four things happened: no port ever appeared, a port
opened and delivered nothing, the device disconnected (with the count), or the
capture window ended with the port still open.

  python3 scripts/collect-sheng-cdc.py --wait 60 --seconds 120
  python3 scripts/collect-sheng-cdc.py --device /dev/cu.usbmodem2101
"""
import argparse
import fcntl
import json
import os
import re
import select
import signal
import subprocess
import sys
import termios
import time

SERIAL = 'ShengXnuUsbDebug'
EXPLICIT = []


sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from sheng_cdc_port import serial_nodes  # noqa: E402 - path set on the line above


def candidates():
    """Only a node whose USB device reports the serial. Never a guess.

    A renamed or unrelated usbmodem node would give this tool another device's
    bytes with this device's name on them, so there is no fallback.
    """
    if EXPLICIT:
        return [path for path in EXPLICIT if os.path.exists(path)]
    return sorted(serial_nodes(SERIAL))


def configure(fd):
    attrs = termios.tcgetattr(fd)
    attrs[0] = termios.IGNBRK
    attrs[1] = 0
    attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
    attrs[3] = 0
    attrs[4] = attrs[5] = termios.B115200
    attrs[6][termios.VMIN] = 0
    attrs[6][termios.VTIME] = 0
    termios.tcsetattr(fd, termios.TCSANOW, attrs)
    try:
        fcntl.ioctl(fd, termios.TIOCEXCL, 0)
    except OSError as error:
        print('warning: cannot claim %s exclusively (%s); keep other readers off it'
              % (fd, error), file=sys.stderr)


def open_port(deadline):
    reason = 'no node'
    announced = None
    while True:
        for path in candidates():
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
            except OSError as error:
                reason = '%s: %s' % (path, error.strerror)
                continue
            try:
                configure(fd)
            except (OSError, termios.error) as error:
                os.close(fd)
                reason = '%s: %s' % (path, error)
                continue
            return fd, path
        if deadline is not None and time.time() >= deadline:
            return None, reason
        if reason != announced:
            print('waiting: %s' % reason, file=sys.stderr)
            announced = reason
        time.sleep(0.5)


def main():
    global SERIAL
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--output', help='capture directory (default: under $TMPDIR)')
    parser.add_argument('--wait', type=float, default=0.0,
                        help='seconds to wait for the device (0 waits forever)')
    parser.add_argument('--seconds', type=float, default=0.0,
                        help='stop after this many seconds of capture (0 = forever)')
    parser.add_argument('--tail', action='store_true', help='print the bytes as they arrive')
    parser.add_argument('--list', action='store_true')
    parser.add_argument('--serial', default=SERIAL)
    parser.add_argument('--device', action='append', default=[], metavar='PATH')
    args = parser.parse_args()
    SERIAL = args.serial
    EXPLICIT.extend(args.device)

    if args.list:
        found = args.device or serial_nodes(SERIAL)
        print('\n'.join(found) if found else 'no node reports USB serial ' + SERIAL)
        return 0

    output = args.output or os.path.join(os.environ.get('TMPDIR', '/tmp'),
                                         time.strftime('sheng-cdc-%Y%m%d-%H%M%S'))
    os.makedirs(output, exist_ok=True)
    log_path = os.path.join(output, 'cdc.log')
    stamps_path = os.path.join(output, 'cdc.stamps')
    events_path = os.path.join(output, 'cdc.events')
    lock_path = os.path.join(output, '.collector.lock')

    lock = open(lock_path, 'w')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print('another collector owns %s' % output, file=sys.stderr)
        return 2

    stop = {'requested': False}

    def finish(_signum, _frame):
        stop['requested'] = True

    signal.signal(signal.SIGINT, finish)
    signal.signal(signal.SIGTERM, finish)

    deadline = time.time() + args.wait if args.wait > 0 else None
    started = time.time()
    end = started + args.seconds if args.seconds > 0 else None

    def event(kind, generation, detail=''):
        with open(events_path, 'ab', buffering=0) as events:
            events.write(('%d %s %d %s\n' % (int(time.time() * 1000), kind, generation, detail)).encode())

    fd, path = open_port(deadline)
    if fd is None:
        event('never-enumerated', 0, path)
        print('no %s port appeared%s' % (SERIAL, ' within %.0fs' % args.wait if args.wait else ''),
              file=sys.stderr)
        record = {'usb_serial': SERIAL, 'log': log_path, 'bytes': 0, 'generations': 0,
                  'ending': 'never-enumerated', 'opened': False, 'started': started,
                  'seconds': time.time() - started, 'hardware_verified': False}
        with open(os.path.join(output, 'capture.json'), 'w') as stream:
            json.dump(record, stream, indent=2)
            stream.write('\n')
        return 3

    generation = 0
    total = 0
    disconnects = 0
    with open(log_path, 'ab', buffering=0) as log, \
            open(stamps_path, 'ab', buffering=0) as stamps:
        while not stop['requested'] and (end is None or time.time() < end):
            generation += 1
            event('open', generation, path)
            stamps.write(('%d 0 %d\n' % (int(time.time() * 1000), generation)).encode())
            print('capturing %s -> %s (generation %d)' % (path, log_path, generation), flush=True)
            while not stop['requested'] and (end is None or time.time() < end):
                try:
                    readable, _, _ = select.select([fd], [], [], 0.25)
                except OSError:
                    readable = [fd]
                if not readable:
                    if not os.path.exists(path):
                        break
                    continue
                try:
                    chunk = os.read(fd, 4096)
                except OSError as error:
                    if error.errno in (5, 6, 19):  # EIO, ENXIO, ENODEV
                        chunk = b''
                    else:
                        raise
                if not chunk:
                    # A zero read on a still-present port is not a disconnect on
                    # macOS; only a vanished node or a failing read is.
                    continue
                log.write(chunk)
                stamps.write(('%d %d %d\n' % (int(time.time() * 1000), len(chunk), generation)).encode())
                total += len(chunk)
                if args.tail:
                    sys.stdout.buffer.write(chunk)
                    sys.stdout.buffer.flush()
            try:
                os.close(fd)
            except OSError:
                pass
            event('close', generation, str(total))
            if stop['requested'] or (end is not None and time.time() >= end):
                break
            disconnects += 1
            event('gone', generation, str(total))
            marker = '\n--- collector: reconnecting after %d bytes ---\n' % total
            print(marker.strip(), flush=True)
            fd, path = open_port(end)
            if fd is None:
                event('not-reclaimed', generation + 1, path)
                break

    if fd is not None:
        try:
            os.close(fd)
        except OSError:
            pass

    if total == 0:
        ending = 'opened-no-data'
    elif disconnects:
        ending = 'disconnected'
    else:
        ending = 'window-ended'
    record = {'usb_serial': SERIAL, 'device': path, 'log': log_path, 'stamps': stamps_path,
              'events': events_path, 'bytes': total, 'generations': generation,
              'disconnects': disconnects, 'ending': ending, 'opened': True,
              'started': started, 'seconds': time.time() - started,
              'hardware_verified': False}
    with open(os.path.join(output, 'capture.json'), 'w') as stream:
        json.dump(record, stream, indent=2)
        stream.write('\n')
    if total != sum(int(line.split()[1]) for line in open(stamps_path) if len(line.split()) == 3):
        print('warning: the byte total does not match cdc.stamps', file=sys.stderr)
    print('captured %d bytes in %d generation(s), ending %s -> %s'
          % (total, generation, ending, log_path), flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
