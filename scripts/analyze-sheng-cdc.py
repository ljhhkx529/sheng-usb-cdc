#!/usr/bin/env python3
"""Say what one sheng CDC capture can and cannot prove.

Two inputs: cdc.log, the device bytes exactly as they arrived, and cdc.stamps,
one line per read with the arrival time, the byte count and the connection
generation. Lines are split on the raw bytes, so a CRLF, a bare CR, a UTF-8
sequence cut in half by a read boundary and a line that never got its newline
all keep their true byte offsets. Each line is then dated by the first read
whose cumulative end reaches that offset: when several lines share one read,
their order is known and their time difference is not.

The report never concludes that the machine died. A heartbeat that keeps
arriving after the last ordinary line proves the worker and the transport were
alive; a beat that stops first proves the worker stopped; no beat at all proves
nothing about the machine, because a boot without cdc-heartbeat=1 has none.

  python3 scripts/analyze-sheng-cdc.py cdc-logs/hb1
"""
import json
import os
import sys


def reads(path):
    """(epoch-ms, bytes, generation) per read, open markers included."""
    out = []
    if not os.path.exists(path):
        return out
    with open(path) as stream:
        for line in stream:
            parts = line.split()
            if len(parts) == 3:
                out.append((int(parts[0]), int(parts[1]), int(parts[2])))
            elif len(parts) == 2:
                out.append((int(parts[0]), int(parts[1]), 1))
    return out


def table(rows):
    """(end offset, epoch-ms, generation, read index) for every byte-carrying read."""
    end, out = 0, []
    for index, (when, count, generation) in enumerate(rows):
        if not count:
            continue
        end += count
        out.append((end, when, generation, index))
    return out


def date(table_rows, offset):
    """The first read whose cumulative end reaches this byte offset."""
    for end, when, generation, index in table_rows:
        if end >= offset:
            return when, generation, index
    return (table_rows[-1][1], table_rows[-1][2], table_rows[-1][3]) if table_rows else (None, 0, 0)


def split_lines(data):
    """(start, end exclusive of the break, end including it) for every line."""
    lines, start, at = [], 0, 0
    while at < len(data):
        byte = data[at]
        if byte in (0x0a, 0x0d):
            end = at
            at += 1
            if byte == 0x0d and at < len(data) and data[at] == 0x0a:
                at += 1
            lines.append((start, end, at))
            start = at
            continue
        at += 1
    if start < len(data):
        lines.append((start, len(data), len(data)))
    return lines


def number(tokens, name):
    for token in tokens:
        if token.startswith(name + '='):
            try:
                return int(token[len(name) + 1:])
            except ValueError:
                try:
                    return float(token[len(name) + 1:])
                except ValueError:
                    return None
    return None


def main():
    if len(sys.argv) != 2:
        raise SystemExit(__doc__.splitlines()[0])
    root = sys.argv[1]
    log_path = os.path.join(root, 'cdc.log')
    stamps_path = os.path.join(root, 'cdc.stamps')
    events_path = os.path.join(root, 'cdc.events')
    data = open(log_path, 'rb').read() if os.path.exists(log_path) else b''
    rows = reads(stamps_path)
    dated = table(rows)

    print('capture       %s' % root)
    print('log           %d bytes' % len(data))
    if not rows:
        if not data:
            print('verdict       UNKNOWN: no stamps and no bytes; the collector never opened a port')
        else:
            print('verdict       UNKNOWN: %d bytes and no stamps; this capture predates arrival times'
                  % len(data))
        return 0
    opens = sum(1 for when, count, generation in rows if count == 0)
    print('generations   %d open marker(s), %d read(s)' %
          (opens, sum(1 for row in rows if row[1])))
    if events_path and os.path.exists(events_path):
        kinds = {}
        for line in open(events_path):
            parts = line.split()
            if len(parts) >= 2:
                kinds[parts[1]] = kinds.get(parts[1], 0) + 1
        if kinds:
            print('events        ' + ' '.join('%s=%d' % item for item in sorted(kinds.items())))

    if not data:
        record = {}
        capture = os.path.join(root, 'capture.json')
        if os.path.exists(capture):
            record = json.load(open(capture))
        print('verdict       open-but-empty: the port was opened and delivered no byte (%s)'
              % record.get('ending', 'no capture.json'))
        return 0

    lines = split_lines(data)
    ordinary = []
    beats = []
    replies = []
    for start, end, reached in lines:
        text = data[start:end].decode('utf-8', 'replace').replace('\r', '')
        when, generation, index = date(dated, reached)
        item = {'text': text, 'start': start, 'end': end, 'time': when,
                'generation': generation, 'read': index}
        if text.startswith('[hb]'):
            beats.append(item)
        elif text.startswith('SXNU1R'):
            replies.append(item)
        elif text:
            ordinary.append(item)

    print('lines         %d ordinary, %d heartbeat, %d control reply'
          % (len(ordinary), len(beats), len(replies)))
    print('ends mid-line %s' % ('yes' if data[-1:] not in (b'\n', b'\r') else 'no'))
    if ordinary:
        last = ordinary[-1]
        print('last line     %r at +%.3fs (read %d, generation %d)'
              % (last['text'][:64], (last['time'] - rows[0][0]) / 1000.0,
                 last['read'], last['generation']))
    if replies:
        print('last reply    %r' % replies[-1]['text'][:80])

    if not beats:
        print('verdict       UNKNOWN about the machine: this boot produced no [hb] line, so the '
              'moment the last log line arrived says nothing about whether the kernel kept '
              'running. A heartbeat needs cdc-heartbeat=1 and a running poll worker.')
        return 0

    first, last = beats[0], beats[-1]
    tokens = last['text'].split()
    print('heartbeats    %d, first at +%.3fs, last at +%.3fs'
          % (len(beats), (first['time'] - rows[0][0]) / 1000.0,
             (last['time'] - rows[0][0]) / 1000.0))
    print('device time   t=%s..%s tick=%s..%s poll=%s..%s step=%s..%s'
          % (number(first['text'].split(), 't'), number(tokens, 't'),
             number(first['text'].split(), 'tick'), number(tokens, 'tick'),
             number(first['text'].split(), 'poll'), number(tokens, 'poll'),
             number(first['text'].split(), 'step'), number(tokens, 'step')))
    print('counters      ovf=%s ctn=%s io=%s dtr=%s cfg=%s'
          % (number(tokens, 'ovf'), number(tokens, 'ctn'), number(tokens, 'io'),
             number(tokens, 'dtr'), number(tokens, 'cfg')))

    # Two clocks, two scales: t counts counter/counter_frequency, tn counts the
    # same counter through absolutetime_to_nanoseconds. Comparing either with the
    # host's read timestamps says which one the hardware agrees with.
    #
    # A large factor is not automatically a clock fault. A capture that attaches
    # after the device has been printing reads a backlog: the ring already holds
    # beats generated seconds or minutes earlier, so they arrive far faster than
    # they were produced. The clock line printed at init settles which case it is,
    # because it names the frequency both the firmware and the kernel use.
    clocks = [item['text'] for item in ordinary if 'CDC CLOCK' in item['text']]
    span = last['time'] - first['time']
    if span > 1000:
        for scale in ('t', 'tn'):
            low, high = number(first['text'].split(), scale), number(tokens, scale)
            if low is None or high is None:
                continue
            device = float(high) - float(low)
            if scale == 'tn':
                device /= 1000.0
            factor = device / (span / 1000.0)
            print('clock         %s advanced %.2f s over %.2f s of wall time, factor %.2f'
                  % (scale, device, span / 1000.0, factor))
        first_t = number(first['text'].split(), 't')
        if clocks and first_t is not None:
            print('clock base    %s' % clocks[-1].strip()[:100])
        if factor > 1.2:
            print('clock         the beats arrived faster than the device generated them, so this '
                  'capture drained a backlog instead of measuring a live clock. Compare the '
                  "first beat's t= with the CLOCK mono_ms above: a gap of many seconds is "
                  'backlog, and no clock fault follows from it.')
        elif factor < 0.8:
            print('clock         the beats arrived slower than the device generated them, which '
                  'means reads were batched or the port stalled; the clock itself is not the '
                  'conclusion to draw from this line.')
    if not ordinary:
        print('verdict       heartbeat-only capture: the transport and the worker ran, and this '
              'log carries no ordinary line to compare them with')
        return 0
    if last['read'] == ordinary[-1]['read']:
        print('verdict       ORDER only: the last log line and the last heartbeat arrived in the '
              'same read, so their order is known and their time difference is not')
        return 0
    if last['time'] > ordinary[-1]['time']:
        print('verdict       the worker kept beating after the last log line (%.3fs by arrival, '
              'read %d after read %d): the machine was alive and the printing stopped'
              % ((last['time'] - ordinary[-1]['time']) / 1000.0,
                 last['read'], ordinary[-1]['read']))
        return 0
    print('verdict       the last heartbeat arrived before the last log line (read %d, line read '
          '%d): the worker stopped first; this says nothing about the machine'
          % (last['read'], ordinary[-1]['read']))
    return 0


if __name__ == '__main__':
    sys.exit(main())
