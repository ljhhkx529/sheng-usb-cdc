#!/usr/bin/env python3
"""Resolve the pid 1 block records a sheng CDC capture carries to symbols.

The kernel patch stores, for pid 1 only, the frame addresses of the wait it is
about to enter (osfmk/kern/sched_prim.c:thread_block_reason). It stores them
unslid, so they address the linked kernel image and a symbol table from the same
kernel.macho resolves them without knowing the KASLR slide.

The records are printed by the poll worker, not by the scheduler path, so their
arrival time in the capture says nothing about when pid 1 blocked; the capture's
own ordering is the only ordering they have.

No reply, no window and no line assembly happens here: this reads finished
bytes and prints what they mean.
"""
import argparse
import bisect
import json
import re
import subprocess
import sys

DEFAULT_NM = '/usr/bin/nm'

BLOCK = re.compile(
    r'P1 BLOCK n=(?P<n>\d+) cpu=(?P<cpu>\d+) why=(?P<why>\d+) '
    r'ev=(?P<ev>[0-9a-f]+)(?: bt=(?P<bt>[0-9a-f,]*))?')
QUIET = re.compile(
    r'P1 QUIET blocks=(?P<blocks>\d+) last_cpu=(?P<cpu>\d+) '
    r'last_ev=(?P<ev>[0-9a-f]+) last_bt0=(?P<bt0>[0-9a-f]+)')


def load_symbols(image, nm=DEFAULT_NM):
    """Return (addresses, names) sorted by address from a Mach-O kernel."""
    result = subprocess.run([nm, '-n', str(image)], capture_output=True, text=True)
    if result.returncode:
        raise SystemExit('%s failed: %s' % (nm, result.stderr.strip()[:200]))
    addresses, names = [], []
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) < 3 or len(parts[0]) != 16:
            continue
        try:
            address = int(parts[0], 16)
        except ValueError:
            continue
        if parts[1] in ('U', 'u', 'UNDEF'):
            continue
        addresses.append(address)
        names.append(parts[2])
    if not addresses:
        raise SystemExit('no defined symbols in %s' % image)
    order = sorted(range(len(addresses)), key=addresses.__getitem__)
    return [addresses[i] for i in order], [names[i] for i in order]


def resolve(symbols, address):
    addresses, names = symbols
    if not address:
        return None, 0
    index = bisect.bisect_right(addresses, address) - 1
    if index < 0:
        return None, 0
    return names[index], address - addresses[index]


def frames(record):
    return [int(x, 16) for x in record['bt'].split(',') if x] if record.get('bt') else []


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('capture', help='cdc.log or a raw capture file')
    parser.add_argument('--kernel', required=True, help='kernel.macho from the same build')
    parser.add_argument('--nm', default=DEFAULT_NM)
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)

    symbols = load_symbols(args.kernel, args.nm)
    records = []
    with open(args.capture, 'rb') as handle:
        for number, raw in enumerate(handle, 1):
            line = raw.decode('utf-8', 'replace').rstrip('\r\n')
            match = BLOCK.search(line)
            if match:
                record = match.groupdict()
                record['kind'] = 'block'
                record['line'] = number
                record['frames'] = frames(record)
                records.append(record)
                continue
            match = QUIET.search(line)
            if match:
                record = match.groupdict()
                record['kind'] = 'quiet'
                record['line'] = number
                record['frames'] = [int(record['bt0'], 16)] if record['bt0'] else []
                records.append(record)

    resolved = []
    for record in records:
        entry = {'kind': record['kind'], 'line': record['line']}
        for key in ('n', 'blocks', 'cpu', 'why', 'ev'):
            if record.get(key) is not None:
                entry[key] = record[key]
        entry['frames'] = [
            {'address': '%x' % address, 'symbol': name,
             'offset': '+0x%x' % offset if name else ''}
            for address in record['frames']
            for name, offset in [resolve(symbols, address)]
        ]
        resolved.append(entry)

    if args.json:
        json.dump(resolved, sys.stdout, indent=2)
        sys.stdout.write('\n')
        return 0

    if not resolved:
        print('no pid 1 block records in %s' % args.capture)
        print('a boot without the probe, or a run that never blocked pid 1, looks like this')
        return 0

    for entry in resolved:
        if entry['kind'] == 'quiet':
            print('P1 QUIET blocks=%s last_cpu=%s last_ev=0x%s (line %d)'
                  % (entry['blocks'], entry['cpu'], entry['ev'], entry['line']))
        else:
            print('P1 BLOCK n=%s cpu=%s why=%s ev=0x%s (line %d)'
                  % (entry['n'], entry['cpu'], entry['why'], entry['ev'], entry['line']))
        for index, frame in enumerate(entry['frames']):
            if frame['symbol']:
                print('  bt[%d] %s %s%s' % (index, frame['address'],
                                            frame['symbol'], frame['offset']))
            else:
                print('  bt[%d] %s (no symbol)' % (index, frame['address']))
    print('%d record(s) from %s' % (len(resolved), args.capture))
    return 0


if __name__ == '__main__':
    sys.exit(main())
