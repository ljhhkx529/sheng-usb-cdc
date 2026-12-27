#!/usr/bin/env python3
"""Host checks for the sheng CDC capture and analysis tools.

Everything here runs without the tablet: a pseudo-terminal stands in for the
device, and the frames are the ones the tools really send. The checks cover the
three things a capture is supposed to guarantee: the log holds the device bytes
and nothing else, every byte carries the arrival time of the read that
delivered it, and the analyzer refuses to conclude more than the heartbeats
prove.

  python3 scripts/check-sheng-cdc-tools-host.py
"""
import json
import os
import re
import pty
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time

HERE = os.path.dirname(os.path.abspath(__file__))


def load(name):
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def check(ok, what):
    print(('ok   ' if ok else 'FAIL ') + what)
    return 0 if ok else 1


def run(args, timeout=60):
    return subprocess.run([sys.executable, '-B'] + args, capture_output=True, text=True, timeout=timeout)


def collector_with_pty(bursts, seconds, write=None):
    """Run the collector on a pty and return its output directory."""
    root = tempfile.mkdtemp(prefix='sheng-cdc-tools-')
    master, slave = pty.openpty()
    name = os.ttyname(slave)
    process = subprocess.Popen(
        [sys.executable, '-B', os.path.join(HERE, 'collect-sheng-cdc.py'),
         '--device', name, '--output', root, '--seconds', str(seconds)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    time.sleep(0.6)
    for burst in bursts or ():
        os.write(master, burst)
        time.sleep(0.3)
    process.wait(timeout=seconds + 30)
    os.close(master)
    os.close(slave)
    return root, process


def main():
    failures = 0
    control = load('cdc-control')

    # 1. The frames the tool sends still match the header, byte for byte.
    hello = control.frame(0, 0, 'HELLO')
    failures += check(hello.startswith(b'SXNU1 0000000000000000 00000000 HELLO '),
                      'HELLO is session 0, sequence 0')
    failures += check(len(hello.split()[-1]) == 8 and hello.endswith(b'\n'),
                      'a request ends with an 8 hex CRC and a newline')

    # 2. A reply is only accepted when its CRC, session, sequence, verb and
    #    status all match.
    import binascii
    def reply(session, seq, verb, status, text=''):
        body = 'SXNU1R %016x %08x %s %s%s' % (session, seq, verb, status,
                                              (' ' + text) if text else '')
        return body + ' %08x' % (binascii.crc32(body.encode()) & 0xffffffff)

    good = reply(0x11, 0, 'HELLO', 'OK', 'session=0000000000000011 last_seq=00000000 control=1')
    parsed = control.parse_reply(good, seq=0, verb='HELLO')
    failures += check(parsed is not None and parsed['status'] == 'OK', 'a well-formed HELLO reply parses')
    failures += check(control.numeric_field(parsed, 'last_seq') == 0,
                      'HELLO carries last_seq, so the tool can start after it')
    broken = good[:-1] + ('0' if good[-1] != '0' else '1')
    failures += check(control.parse_reply(broken) is None, 'a flipped CRC digit is refused')
    failures += check(control.parse_reply(good, session=0x22) is None, 'another session is refused')
    failures += check(control.parse_reply(good, seq=1) is None, 'another sequence is refused')
    failures += check(control.parse_reply(good, verb='PING') is None, 'another verb is refused')
    failures += check(control.parse_reply(reply(0x11, 0, 'PING', 'MAYBE')) is None,
                      'a status that is neither OK nor ERR is refused')

    # 3. The collector keeps the device bytes exactly, stamps every read, and
    #    never writes its own markers into the log.
    bursts = [b'[bp] alpha\r\n', b'[hb] t=1.0 tick=1\r\n', b'partial']
    root, process = collector_with_pty(bursts, 2.5)
    log = open(os.path.join(root, 'cdc.log'), 'rb').read()
    expected = b''.join(bursts)
    failures += check(log == expected, 'cdc.log is the device bytes, byte for byte')
    stamps = [line.split() for line in open(os.path.join(root, 'cdc.stamps')) if line.strip()]
    failures += check(all(len(row) == 3 for row in stamps), 'every stamp has time, bytes and generation')
    delivered = sum(int(row[1]) for row in stamps)
    failures += check(delivered == len(expected), 'the stamps account for every byte (%d)' % delivered)
    record = json.load(open(os.path.join(root, 'capture.json')))
    failures += check(record['ending'] == 'window-ended', 'a capture that ran its window says so')
    failures += check(os.path.exists(os.path.join(root, 'cdc.events')), 'connection events go to cdc.events')
    failures += check(b'collector:' not in log, 'no collector marker is written into cdc.log')
    shutil.rmtree(root)

    # 4. An opened port with no bytes is not "zero bytes of a stall".
    root, process = collector_with_pty([], 1.5)
    record = json.load(open(os.path.join(root, 'capture.json')))
    failures += check(record['ending'] == 'opened-no-data' and record['bytes'] == 0,
                      'a silent port is reported as opened-no-data')
    shutil.rmtree(root)

    # 5. A serial nothing reports is never guessed from another usbmodem node.
    root = tempfile.mkdtemp(prefix='sheng-cdc-none-')
    result = run([os.path.join(HERE, 'collect-sheng-cdc.py'), '--serial', 'NoSuchConsole',
                  '--output', root, '--wait', '1'])
    record = json.load(open(os.path.join(root, 'capture.json')))
    failures += check(result.returncode == 3 and record['ending'] == 'never-enumerated',
                      'a serial nothing reports ends as never-enumerated, with no fallback')
    shutil.rmtree(root)

    # 6. The analyzer separates what the bytes prove from what they do not.
    def capture(reads, gaps_ms):
        """reads: one entry per read, so a read can carry several lines."""
        directory = tempfile.mkdtemp(prefix='sheng-cdc-analyze-')
        data = b''.join(reads)
        open(os.path.join(directory, 'cdc.log'), 'wb').write(data)
        when, rows = 1000000, []
        for piece, gap in zip(reads, gaps_ms):
            when += gap
            rows.append('%d %d 1' % (when, len(piece)))
        open(os.path.join(directory, 'cdc.stamps'), 'w').write(
            '1000000 0 1\n' + '\n'.join(rows) + '\n')
        return directory

    same = capture([b'[bp] one\n[hb] t=1 tick=1\n'], [10])
    out = run([os.path.join(HERE, 'analyze-sheng-cdc.py'), same]).stdout
    failures += check('ORDER only' in out, 'a beat in the same read as the last line claims order only')
    later = capture([b'[bp] one\n', b'[hb] t=1 tick=1\n', b'[hb] t=2 tick=2\n'], [10, 500, 500])
    out = run([os.path.join(HERE, 'analyze-sheng-cdc.py'), later]).stdout
    failures += check('kept beating after the last log line' in out,
                      'a beat after the last line says the machine was alive')
    none = capture([b'[bp] one\n', b'[bp] two\n'], [10, 10])
    out = run([os.path.join(HERE, 'analyze-sheng-cdc.py'), none]).stdout
    failures += check('UNKNOWN about the machine' in out, 'no heartbeat means no verdict about the machine')
    shutil.rmtree(same)
    shutil.rmtree(later)
    shutil.rmtree(none)

    # 7. The panel's phase table must follow the transport enum, or a boot shows
    #    the wrong name and colour for its phase.
    #    The panel itself is a package source, so a checkout that holds only the
    #    transport and the tools has nothing to compare against: say so and keep
    #    the rest of the checks running.
    #    A board checkout carries the whole panel file; a checkout that holds
    #    only the transport carries the extracted CDC regions of it.
    panel_path = next((path for path in (
        os.path.join(HERE, '..', 'package', 'BootProgress.c'),
        os.path.join(HERE, '..', 'package', 'usb-debug', 'BootProgress-cdc.c'))
        if os.path.exists(path)), None)
    order = ['NOT_INIT', 'DISABLED', 'INSPECT', 'WAIT_PWR', 'PREPARING',
             'ACTIVE', 'REFUSED', 'IO_FAILED', 'STOPPED']
    if panel_path is None:
        print('skip the panel phase table: no BootProgress.c in this checkout')
    else:
        panel = open(panel_path).read()
        table = re.search(r'names\[9\]=\{([^}]*)\}', panel)
        names = [item.strip().strip('"') for item in table.group(1).split(',')] if table else []
        failures += check(names == order, "the panel names the nine phases in the enum order")
        accent = re.search(r'accent=\(state==(\d+)\)\?0xff00ff00:.*?0xffffff00', panel)
        failures += check(bool(accent) and int(accent.group(1)) == order.index('ACTIVE'),
                          "the panel paints ACTIVE green and the waiting phases amber")

    # Port identity: real ioreg output puts the serial on the USB device node and
    # IOCalloutDevice on a service several levels below it, so a matcher that
    # reads one printed block per device finds nothing at all. The depths below
    # mirror ioreg -p IOService -l -c IOSerialBSDClient on the attached tablet.
    tree = textwrap.dedent('''\
        +-o Root  <class IORegistryEntry, id 0x1>
          +-o AppleUSBHostController  <class AppleUSBHostController, id 0x2>
            +-o Sheng XNU Debug@02100000  <class IOUSBHostDevice, id 0x3>
              {
                "USB Serial Number" = "ShengXnuUsbDebug"
              }
              +-o IOUSBHostInterface@1  <class IOUSBHostInterface, id 0x4>
                +-o AppleUSBACMData  <class AppleUSBACMData, id 0x5>
                  +-o IOSerialBSDClient  <class IOSerialBSDClient, id 0x6>
                    {
                      "IOCalloutDevice" = "/dev/cu.usbmodem2101"
                    }
            +-o Other Device@02200000  <class IOUSBHostDevice, id 0x7>
              {
                "USB Serial Number" = "ShengXnuUsbDebug2"
              }
              +-o IOUSBHostInterface@1  <class IOUSBHostInterface, id 0x8>
                +-o IOSerialBSDClient  <class IOSerialBSDClient, id 0x9>
                  {
                    "IOCalloutDevice" = "/dev/cu.usbmodem2201"
                  }
            +-o Anonymous@02300000  <class IOUSBHostDevice, id 0xa>
              +-o IOUSBHostInterface@1  <class IOUSBHostInterface, id 0xb>
                +-o IOSerialBSDClient  <class IOSerialBSDClient, id 0xc>
                  {
                    "IOCalloutDevice" = "/dev/cu.usbmodem2301"
                  }
        ''')
    port = load('sheng_cdc_port')
    every = lambda path: True
    failures += check(
        port.serial_nodes(report=tree, exists=every) == ['/dev/cu.usbmodem2101'],
        'the serial on an ancestor device node finds its own callout device')
    failures += check(
        port.serial_nodes(serial='ShengXnuUsbDebug2', report=tree, exists=every)
        == ['/dev/cu.usbmodem2201'],
        'two devices in one tree each map to their own node')
    failures += check(
        port.serial_nodes(report=tree, exists=lambda path: False) == [],
        'a matching node that is absent from /dev is dropped, not substituted')
    skewed = capture([b'[hb] t=100.000 tick=10\n', b'[hb] t=121.000 tick=10\n'],
                     [0, 2100])
    out = run([os.path.join(HERE, 'analyze-sheng-cdc.py'), skewed]).stdout
    failures += check('factor 10.00' in out,
                      'a device clock running ten times the wall clock is reported, not hidden')
    failures += check('drained a backlog' in out,
                      'beats arriving faster than they were generated are called backlog, '
                      'not a clock fault')
    shutil.rmtree(skewed)
    steady = capture([b'[hb] t=100.000 tick=10\n', b'[hb] t=102.200 tick=10\n'], [0, 2200])
    out = run([os.path.join(HERE, 'analyze-sheng-cdc.py'), steady]).stdout
    failures += check('factor 1.00' in out and 'backlog' not in out,
                      'a clock that matches the wall clock is reported plainly, with no backlog note')
    shutil.rmtree(steady)
    print('PASS: capture, stamps, identity and verdicts' if not failures
          else 'FAIL: %d of the checks above' % failures)
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(main())
