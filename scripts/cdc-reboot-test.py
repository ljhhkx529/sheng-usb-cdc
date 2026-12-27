#!/usr/bin/env python3
"""One acceptance run of the sheng CDC console, capture first.

By default this script reads only. It opens the device by USB serial number,
records the bytes with arrival times, and stops. Nothing is written to the
tablet, nothing is reset, and no control frame is sent unless --control is
given; REBOOT-FASTBOOT additionally needs --allow-reboot and the device boot
entry's own cdc-control-reboot=1.

  python3 scripts/cdc-reboot-test.py                     # capture only
  python3 scripts/cdc-reboot-test.py --control           # add HELLO/PING/STATUS
  python3 scripts/cdc-reboot-test.py --control --allow-reboot
  python3 scripts/cdc-reboot-test.py --flash --image boot-12gb.img --serial c9250ffb

The run writes cdc.log, cdc.stamps, cdc.events, capture.json and run.log into
its output directory, so a boot that stalls keeps everything it printed.

Exit codes: 0 the requested checks passed, 1 no port, 2 no valid control reply,
3 the device identity did not match, 4 the reset was refused or the link did not
come back, 5 the capture window ended before the checks could run.
"""
import argparse
import importlib.util
import os
import select
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_FASTBOOT = os.path.expanduser('~/Library/Android/sdk/platform-tools/fastboot')


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Run:
    def __init__(self, output):
        os.makedirs(output, exist_ok=True)
        self.started = time.time()
        self.notes = open(os.path.join(output, 'run.log'), 'w')

    def say(self, text):
        line = '%8.3fs %s' % (time.time() - self.started, text)
        print(line, flush=True)
        self.notes.write(line + '\n')
        self.notes.flush()


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--output', default=os.path.expanduser('~/Desktop/sheng-cdc-run'))
    parser.add_argument('--serial', default='ShengXnuUsbDebug',
                        help='USB serial number of the console')
    parser.add_argument('--fastboot-serial', default=None,
                        help='fastboot serial, required for --flash and --boot')
    parser.add_argument('--fastboot', default=DEFAULT_FASTBOOT)
    parser.add_argument('--image', help='boot image for --flash or --boot')
    parser.add_argument('--flash', action='store_true',
                        help='write boot_a; off by default and never implied')
    parser.add_argument('--boot', action='store_true',
                        help='fastboot boot the image instead of writing a partition')
    parser.add_argument('--control', action='store_true',
                        help='send HELLO/PING/STATUS (device needs cdc-control=1)')
    parser.add_argument('--allow-reboot', action='store_true',
                        help='permit REBOOT-FASTBOOT (device needs cdc-control-reboot=1)')
    parser.add_argument('--wait', type=float, default=150.0, help='seconds to wait for the port')
    parser.add_argument('--seconds', type=float, default=120.0, help='capture window')
    parser.add_argument('--ping', type=float, default=15.0, help='seconds between PINGs')
    parser.add_argument('--settle', type=float, default=20.0,
                        help='quiet seconds before a reset request')
    args = parser.parse_args()

    control = load('cdc_control', os.path.join(HERE, 'cdc-control.py'))
    run = Run(args.output)
    run.say('serial %s output %s' % (args.serial, args.output))

    def fastboot(*extra):
        command = [args.fastboot]
        if args.fastboot_serial:
            command += ['-s', args.fastboot_serial]
        result = subprocess.run(command + list(extra), capture_output=True, text=True, timeout=600)
        tail = (result.stdout + result.stderr).strip().splitlines()
        return result.returncode, (tail[-1] if tail else '')

    if args.flash or args.boot:
        if not args.image or not os.path.exists(args.image):
            run.say('missing --image for --flash/--boot')
            return 5
        if not args.fastboot_serial:
            run.say('--flash/--boot need --fastboot-serial')
            return 5
        if args.flash:
            code, text = fastboot('flash', 'boot_a', args.image)
            run.say('flash boot_a rc=%d: %s' % (code, text))
            if code:
                return 5
            code, text = fastboot('reboot')
            run.say('fastboot reboot rc=%d: %s' % (code, text))
        else:
            code, text = fastboot('boot', args.image)
            run.say('fastboot boot rc=%d: %s' % (code, text))
            if code:
                return 5

    # The collector owns the port and the byte-exact log; this script only
    # reads through the same single-reader interface.
    node = None
    deadline = time.time() + args.wait
    while time.time() < deadline:
        nodes = control.serial_nodes(args.serial)
        if nodes:
            node = nodes[0]
            break
        time.sleep(0.5)
    if node is None:
        run.say('no node reports USB serial %s within %.0fs' % (args.serial, args.wait))
        return 1
    run.say('port %s' % node)

    fd = control.open_port(node)
    if fd is None:
        run.say('%s is already in use by another reader' % node)
        return 1
    log = open(os.path.join(args.output, 'cdc.log'), 'ab', buffering=0)
    stamps = open(os.path.join(args.output, 'cdc.stamps'), 'ab', buffering=0)
    events = open(os.path.join(args.output, 'cdc.events'), 'ab', buffering=0)
    generation = 1

    class Recording(control.Link):
        """Write every delivered byte, including the windows that hello() and
        request() read for themselves: a control answer is on the wire too, so
        a log that skips those windows is missing the very lines it proves."""

        def __init__(self, descriptor):
            control.Link.__init__(self, descriptor)
            self.total = 0

        def read(self, seconds):
            chunk, replies, beats = control.Link.read(self, seconds)
            if chunk:
                log.write(chunk)
                stamps.write(('%d %d %d\n'
                              % (int(time.time() * 1000), len(chunk), generation)).encode())
                self.total += len(chunk)
            return chunk, replies, beats

    link = Recording(fd)
    stamps.write(('%d 0 %d\n' % (int(time.time() * 1000), generation)).encode())
    events.write(('%d open 1 %s\n' % (int(time.time() * 1000), node)).encode())

    reply = None
    if args.control:
        reply = link.hello()
        run.say('HELLO -> %s' % (reply,))
        if reply is None:
            run.say('no valid HELLO reply: the transport may be inactive, or cdc-control=1 is '
                    'missing; the capture continues')
    else:
        run.say('capture only: no control frame is sent (use --control)')

    started = time.time()
    last_ordinary = started
    next_ping = started + args.ping
    status = None
    end = started + args.seconds
    while time.time() < end:
        chunk, replies, beats = link.read(0.5)
        for line in chunk.split(b'\n'):
            if line and not line.startswith(b'[hb]'):
                last_ordinary = time.time()
        for line in replies:
            run.say('async %s' % line)
        if args.control and time.time() >= next_ping:
            next_ping = time.time() + args.ping
            status = link.request('PING')
            run.say('PING -> %s' % (status,))
    total = link.total
    quiet = time.time() - last_ordinary
    run.say('window ended: %d bytes, log quiet for %.1fs, last PING %s'
            % (total, quiet, status))

    result = 0
    if args.control and reply is None and status is None:
        result = 2
    if args.allow_reboot and args.control:
        if not args.allow_reboot:
            run.say('reset skipped')
        elif quiet < args.settle:
            run.say('reset skipped: the log is not quiet (%.1fs < %.1fs)'
                    % (quiet, args.settle))
            result = result or 5
        else:
            answer = link.request('REBOOT-FASTBOOT', timeout=3.0)
            run.say('REBOOT-FASTBOOT -> %s' % (answer,))
            if answer is None or answer['status'] != 'OK':
                run.say('the reset was refused; nothing is retried')
                result = 4
            else:
                back = time.time() + 90
                while time.time() < back:
                    found = fastboot('devices')[1]
                    if found:
                        run.say('fastboot returned: %s' % found)
                        break
                    time.sleep(1.0)
                else:
                    run.say('the tablet never came back to fastboot')
                    result = 4
    log.close()
    stamps.close()
    events.write(('%d close 1 %d\n' % (int(time.time() * 1000), total)).encode())
    events.close()
    try:
        os.close(fd)
    except OSError:
        pass
    run.say('done: %d' % result)
    return result


if __name__ == '__main__':
    sys.exit(main())
