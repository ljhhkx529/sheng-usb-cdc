#!/usr/bin/env python3
"""Build and check sheng CDC control frames.

The wire grammar lives in drivers/QcomXnuUsbDebug/kernel/QcomUsbControl.h:

  request  SXNU1 <16 hex session> <8 hex seq> <VERB> <8 hex crc>
  reply    SXNU1R <16 hex session> <8 hex seq> <VERB> <OK|ERR> [text] <8 hex crc>

CRC-32/IEEE covers every byte before the space that precedes it. A reply is
only accepted here when its CRC, its session, its sequence number, its verb and
its status all match what this tool asked for, so a stale or spliced line from
the log stream can never be counted as an answer.

  python3 scripts/cdc-control.py --list
  python3 scripts/cdc-control.py ping
  python3 scripts/cdc-control.py status --device /dev/cu.usbmodem2101

The read-only verbs (HELLO, PING, STATUS) need cdc-control=1 on the boot entry.
REBOOT-FASTBOOT additionally needs cdc-control-reboot=1 and this tool's
--allow-reboot, and it is never retried automatically.
"""
import argparse
import binascii
import fcntl
import os
import re
import select
import subprocess
import sys
import termios
import time

SERIAL = 'ShengXnuUsbDebug'
READ_VERBS = ('HELLO', 'PING', 'STATUS')
REPLY = 'SXNU1R'


def crc32(data):
    return binascii.crc32(data) & 0xffffffff


def frame(session, seq, verb):
    """One request line, newline included."""
    body = 'SXNU1 %016x %08x %s' % (session, seq, verb)
    return ('%s %08x\n' % (body, crc32(body.encode()))).encode()


def parse_reply(line, session=None, seq=None, verb=None):
    """Return the reply as a dict, or None if any part of it does not match."""
    line = line.rstrip('\r\n')
    cut = line.rfind(' ')
    if cut < 0:
        return None
    prefix, crc = line[:cut], line[cut + 1:]
    if len(crc) != 8:
        return None
    try:
        wanted = int(crc, 16)
    except ValueError:
        return None
    if crc32(prefix.encode()) != wanted:
        return None
    parts = prefix.split()
    if len(parts) < 5 or parts[0] != REPLY:
        return None
    try:
        got_session = int(parts[1], 16)
        got_seq = int(parts[2], 16)
    except ValueError:
        return None
    got_verb, status = parts[3], parts[4]
    if status not in ('OK', 'ERR'):
        return None
    if session is not None and got_session != session:
        return None
    if seq is not None and got_seq != seq:
        return None
    if verb is not None and got_verb != verb:
        return None
    return {'session': got_session, 'seq': got_seq, 'verb': got_verb,
            'status': status, 'rest': ' '.join(parts[5:]), 'tokens': parts[5:]}


def field(reply, name):
    """A key=value from the reply text, or None."""
    if not reply:
        return None
    for token in reply['tokens']:
        if token.startswith(name + '='):
            return token[len(name) + 1:]
    return None


def numeric_field(reply, name):
    value = field(reply, name)
    try:
        return int(value, 16) if value is not None else None
    except ValueError:
        return None


sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from sheng_cdc_port import serial_nodes  # noqa: E402 - path set on the line above


def open_port(path):
    """Open the node as the single reader; None when another process owns it."""
    fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    try:
        attrs = termios.tcgetattr(fd)
    except termios.error:
        os.close(fd)
        return None
    attrs[0] = termios.IGNBRK
    attrs[1] = 0
    attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
    attrs[3] = 0
    attrs[4] = attrs[5] = termios.B115200
    attrs[6][termios.VMIN] = 0
    attrs[6][termios.VTIME] = 0
    try:
        termios.tcsetattr(fd, termios.TCSANOW, attrs)
        termios.tcflush(fd, termios.TCIOFLUSH)
    except termios.error:
        pass
    try:
        fcntl.ioctl(fd, termios.TIOCEXCL, 0)
    except OSError:
        pass
    return fd


class Link:
    """One open node, split into log lines and validated control replies."""

    def __init__(self, fd):
        self.fd = fd
        self.pending = b''
        self.session = None
        self.seq = 0

    def read(self, seconds):
        """Read for a while, returning (log bytes, replies, heartbeats)."""
        end = time.time() + seconds
        log, replies, beats = b'', [], []
        while time.time() < end:
            ready, _, _ = select.select([self.fd], [], [], min(0.05, max(0.0, end - time.time())))
            if not ready:
                continue
            try:
                chunk = os.read(self.fd, 65536)
            except OSError:
                break
            if not chunk:
                break
            log += chunk
            self.pending += chunk
            while b'\n' in self.pending:
                line, self.pending = self.pending.split(b'\n', 1)
                if line.startswith(REPLY.encode()):
                    replies.append(line.decode('utf-8', 'replace'))
                elif line.startswith(b'[hb]'):
                    beats.append(line.decode('utf-8', 'replace'))
        return log, replies, beats

    def hello(self, timeout=2.0):
        """Adopt the device session and the sequence number after last_seq."""
        os.write(self.fd, frame(0, 0, 'HELLO'))
        _, replies, _ = self.read(timeout)
        for line in replies:
            # A HELLO answer carries the new session, so only the sequence and
            # the verb are fixed: this is the one reply whose session the host
            # adopts instead of checking.
            reply = parse_reply(line, seq=0, verb='HELLO')
            if reply and reply['status'] == 'OK':
                self.session = reply['session'] or numeric_field(reply, 'session')
                self.seq = (numeric_field(reply, 'last_seq') or 0) + 1
                return reply
        return None

    def request(self, verb, timeout=2.0):
        if self.session is None and not self.hello():
            return None
        sent = self.seq
        os.write(self.fd, frame(self.session, sent, verb))
        _, replies, _ = self.read(timeout)
        for line in replies:
            reply = parse_reply(line, session=self.session, seq=sent, verb=verb)
            if reply:
                if reply['status'] == 'OK':
                    self.seq = sent + 1
                return reply
        if verb in READ_VERBS:
            # The answer may have been lost after the device committed it. A
            # fresh HELLO reports last_seq, so the next request uses the number
            # the device expects instead of repeating one it already saw.
            self.hello()
        return None


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('verb', nargs='?', default='PING',
                        help='HELLO, PING, STATUS, or REBOOT-FASTBOOT')
    parser.add_argument('--device', action='append', default=[], metavar='PATH')
    parser.add_argument('--serial', default=SERIAL)
    parser.add_argument('--list', action='store_true')
    parser.add_argument('--allow-reboot', action='store_true',
                        help='permit REBOOT-FASTBOOT; it is never retried')
    args = parser.parse_args()

    if args.list:
        nodes = args.device or serial_nodes(args.serial)
        print('\n'.join(nodes) if nodes else 'no node reports USB serial ' + args.serial)
        return 0

    nodes = args.device or serial_nodes(args.serial)
    if not nodes:
        print('no node reports USB serial %s' % args.serial, file=sys.stderr)
        return 3
    fd = open_port(nodes[0])
    if fd is None:
        print('%s is in use by another reader' % nodes[0], file=sys.stderr)
        return 4
    link = Link(fd)
    try:
        verb = args.verb.upper()
        if verb not in READ_VERBS and verb != 'REBOOT-FASTBOOT':
            print('refusing verb %s: only %s are read-only' % (verb, ', '.join(READ_VERBS)),
                  file=sys.stderr)
            return 2
        if verb == 'HELLO':
            reply = link.hello()
        elif verb == 'REBOOT-FASTBOOT':
            if not args.allow_reboot:
                print('REBOOT-FASTBOOT needs --allow-reboot and cdc-control-reboot=1 '
                      'on the boot entry; nothing was sent', file=sys.stderr)
                return 2
            reply = link.request(verb)
        else:
            reply = link.request(verb)
            if reply is None:
                # A frame that raced the previous session is dropped (the device
                # counts it in rej=), and the transport answers the next one.
                # One fresh HELLO plus one resend is enough; anything more would
                # hide a transport that is genuinely not answering.
                link.hello()
                reply = link.request(verb)
        if reply is None:
            print('no matching reply: the transport may be inactive, or '
                  'cdc-control=1 is missing from the boot entry', file=sys.stderr)
            return 1
        print('%s %s %s' % (reply['verb'], reply['status'], reply['rest']))
        return 0 if reply['status'] == 'OK' else 1
    finally:
        os.close(fd)


if __name__ == '__main__':
    sys.exit(main())
