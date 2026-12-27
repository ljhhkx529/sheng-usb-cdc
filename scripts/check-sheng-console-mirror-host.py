#!/usr/bin/env python3
"""Compile and run the console line assembler against the generated transport.

The assembler only exists in the generated source: scripts/build-sheng-usb-debug.py
inserts it, because the pinned module may not be edited. So this check extracts
the two blocks by their markers from the generated file, drops the ARM "yield"
hint so the same code builds on the host, and compiles them into a harness that
records what reaches the ring.

Run from anywhere:

    python3 scripts/check-sheng-console-mirror-host.py [generated QcomXnuUsbDebug.c]

Without an argument it looks for the file under the usual build tree and says so
when the tree has not been assembled yet.
"""
import argparse
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
HARNESS = os.path.join(HERE, '..', 'package', 'usb-debug', 'tests', 'console_mirror_test.c')
# The device repository owns the sources but not the assembly tree, so look
# where uniXNU puts its output, in the places this workspace actually uses.
SEARCH = [path for path in (
    os.environ.get('UNIXNU_OUT'),
    os.path.join(HERE, '..', 'out'),
    os.path.join(HERE, '..', '..', 'sheng-build', 'UniXNU', 'out'),
) if path]

MIRROR_START = '/* sheng: one line, one ring append.'
MIRROR_END = 'int qcom_usb_debug_wait_drained(unsigned int timeout_ms)'
PUTC_START = '/* The kprintf mirror:'
PUTC_END = '\n}\n'


def find_generated(explicit):
    if explicit:
        return explicit
    for base in SEARCH:
        for root, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if d not in ('.cache', 'ios-obj')]
            if 'QcomXnuUsbDebug.c' in files and \
                    root.endswith(os.path.join('sheng-usb-debug', 'src', 'kernel')):
                return os.path.join(root, 'QcomXnuUsbDebug.c')
    return None


def extract(text, start, end):
    """The block that begins with start and stops before end, once only."""
    if text.count(start) != 1:
        raise SystemExit('marker matched %d times: %r' % (text.count(start), start[:40]))
    begin = text.index(start)
    stop = text.index(end, begin)
    return text[begin:stop]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('source', nargs='?')
    parser.add_argument('--keep', action='store_true', help='keep the generated C files')
    args = parser.parse_args()

    source = find_generated(args.source)
    if not source or not os.path.isfile(source):
        print('skip: no generated transport to test (assemble the tree first)')
        return 0
    text = open(source).read()

    mirror = extract(text, MIRROR_START, MIRROR_END)
    putc = extract(text, PUTC_START, PUTC_END) + '}\n'
    # The wait hint is architectural; the harness only exercises the arithmetic
    # and the ordering, which are the same on any host.
    mirror = mirror.replace('__asm__ volatile("yield" ::: "memory");', '')
    putc = putc.replace('__asm__ volatile("yield" ::: "memory");', '')
    if '"yield" :::' in mirror or '"yield" :::' in putc:
        raise SystemExit('the assembler still contains an architecture hint this check cannot map')

    # Two call sites must not leave a held line behind: the drain a reset waits
    # on, and the stop the console reaches before it goes quiet. Both are wiring,
    # not arithmetic, so they are checked in the generated text.
    for name, opening in (('the drain path', 'int qcom_usb_debug_wait_drained(unsigned int timeout_ms)\n{\n'),
                          ('the stop path', 'int qcom_usb_debug_stop(void)\n{\n')):
        at = text.find(opening)
        if at < 0:
            raise SystemExit('%s was not found in the generated transport' % name)
        body = text[at:at + len(opening) + 40]
        if 'mirror_flush();' not in body:
            raise SystemExit('%s does not flush the assembler before it finishes' % name)
    print('ok   the drain and stop paths flush the assembler first')

    work = tempfile.mkdtemp(prefix='sheng-mirror-')
    open(os.path.join(work, 'mirror_under_test.c'), 'w').write(mirror)
    open(os.path.join(work, 'putc_under_test.c'), 'w').write(putc)
    binary = os.path.join(work, 'console_mirror_test')
    compile_cmd = ['xcrun', 'clang', '-std=c11', '-O1', '-Wall', '-Wextra',
                   '-Wno-unused-function', '-I', work,
                   HARNESS, '-o', binary]
    built = subprocess.run(compile_cmd, capture_output=True, text=True)
    if built.returncode != 0:
        sys.stderr.write(built.stderr)
        return 1
    if built.stderr.strip():
        print('compiler notes:\n' + built.stderr.rstrip())
    ran = subprocess.run([binary], capture_output=True, text=True)
    sys.stdout.write(ran.stdout)
    if ran.returncode != 0 and ran.stderr:
        sys.stderr.write(ran.stderr)
    if not args.keep:
        import shutil
        shutil.rmtree(work)
    else:
        print('kept:', work)
    return ran.returncode


if __name__ == '__main__':
    sys.exit(main())
