#!/usr/bin/env python3
"""Cross-check the host control tool against the staged wire header.

The device answers SXNU1 frames whose CRC and sequence rules live in
kernel/QcomUsbControl.h. This test takes the staged copy of that header (the one
the kernel was built from), builds the exact frames scripts/cdc-control.py
sends with that same Python code, and feeds them to the header's own parser in
C. Agreement on both sides is what the host tool depends on.

Run it after scripts/build-sheng-usb-debug.py has staged the transport:

  python3 scripts/check-sheng-cdc-control-host.py

The staging happens inside the build checkout, not here, so point it at that
copy when the default path is empty:

  python3 scripts/check-sheng-cdc-control-host.py --staged \
    <build checkout>/out/<board>/<os>/<target>/tree/build/sheng-usb-debug/src/kernel

The frames and the checks are printed, so a failure names the side that broke.
"""
import importlib.util
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STAGED = ROOT / 'build' / 'sheng-usb-debug' / 'src' / 'kernel' / 'QcomUsbControl.h'
TOOL = ROOT / 'scripts' / 'cdc-control.py'
OUT = ROOT / 'build' / 'sheng-cdc-control'
SESSION = 0x0123456789abcdef


def frames():
    """The host tool's own frames, so the test cannot drift from it."""
    spec = importlib.util.spec_from_file_location('cdc_control', TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    table = {verb: module.frame(SESSION, 1, verb).decode().rstrip('\n')
             for verb in ('PING', 'STATUS', 'REBOOT-FASTBOOT')}
    # HELLO is the one frame a session boots from: zero session, zero sequence.
    table['HELLO'] = module.frame(0, 0, 'HELLO').decode().rstrip('\n')
    return table


PROGRAM = r'''
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include "QcomUsbControl.h"

static int failures, checks;

static void check(int ok, const char *what)
{
    checks++;
    printf("%s %s\n", ok ? "ok  " : "FAIL", what);
    if (!ok) failures++;
}

static int parse(const char *line, struct sxnu_control_frame *frame)
{
    return sxnu_control_parse(line, strlen(line), frame);
}

int main(void)
{
    struct sxnu_control_frame frame;
    struct sxnu_control_state state;
    char broken[128];

    memset(&frame, 0, sizeof frame);
    check(parse(HELLO_LINE, &frame) && frame.verb == SXNU_CONTROL_VERB_HELLO &&
          frame.session == 0 && frame.seq == 0, "HELLO parses with session 0 and seq 0");

    memset(&frame, 0, sizeof frame);
    check(parse(FASTBOOT_LINE, &frame), "REBOOT-FASTBOOT frame parses");
    check(frame.verb == SXNU_CONTROL_VERB_REBOOT_FASTBOOT, "REBOOT-FASTBOOT maps to its verb");
    check(!strcmp(sxnu_control_verb_name(frame.verb), "REBOOT-FASTBOOT"), "verb name round-trips");
    check(frame.verb > SXNU_CONTROL_VERB_HELLO && frame.verb <= SXNU_CONTROL_VERB_SHOTNEXT,
          "the verb sits inside the accept/commit range");

    /* The three other verbs the tool can send still parse. */
    memset(&frame, 0, sizeof frame);
    check(parse(PING_LINE, &frame) && frame.verb == SXNU_CONTROL_VERB_PING, "PING still parses");
    check(parse(STATUS_LINE, &frame) && frame.verb == SXNU_CONTROL_VERB_STATUS, "STATUS still parses");

    /* A single flipped CRC digit must be refused. */
    snprintf(broken, sizeof broken, "%s", FASTBOOT_LINE);
    broken[strlen(broken) - 1] = broken[strlen(broken) - 1] == '0' ? '1' : '0';
    memset(&frame, 0, sizeof frame);
    check(!parse(broken, &frame), "a corrupted CRC is refused");

    /* Sequence rules: HELLO leaves last_seq at zero, every later verb takes the
     * next number, and the wrong number is refused without consuming it. */
    sxnu_control_state_reset(&state, (uint64_t)SESSION_VALUE, 0);
    memset(&frame, 0, sizeof frame);
    check(parse(FASTBOOT_LINE, &frame), "the fastboot frame parses again");
    check(frame.seq == 1, "the tool numbers its first command 1");
    check(sxnu_control_accept(&state, &frame) == SXNU_CONTROL_VERB_REBOOT_FASTBOOT,
          "sequence 1 is accepted on a fresh session");
    check(sxnu_control_commit(&state, &frame, frame.verb), "sequence 1 commits");
    check(sxnu_control_accept(&state, &frame) == SXNU_CONTROL_VERB_INVALID,
          "a repeated sequence is refused");
    frame.seq = 2;
    check(sxnu_control_accept(&state, &frame) == SXNU_CONTROL_VERB_REBOOT_FASTBOOT,
          "sequence 2 follows");

    /* And a frame for another session is refused. */
    frame.session = (uint64_t)SESSION_VALUE + 1u;
    frame.seq = 3;
    check(sxnu_control_accept(&state, &frame) == SXNU_CONTROL_VERB_INVALID,
          "a frame for another session is refused");

    printf(failures ? "FAIL: %d of %d checks\n" : "PASS: %d checks of the control wire format\n", failures ? failures : checks, checks);
    return failures ? 1 : 0;
}
'''


def main():
    staged = STAGED
    if '--staged' in sys.argv:
        staged = Path(sys.argv[sys.argv.index('--staged') + 1]).resolve()
        if staged.is_dir():
            staged = staged / 'QcomUsbControl.h'
    if not staged.is_file():
        raise SystemExit('FAIL: %s missing; run scripts/build-sheng-usb-debug.py first, '
                         'or pass --staged <staged kernel directory>' % staged)
    table = frames()
    source = PROGRAM
    source = source.replace('SESSION_VALUE', '0x%016xULL' % SESSION)
    source = source.replace('HELLO_LINE', '"%s"' % table['HELLO'])
    source = source.replace('PING_LINE', '"%s"' % table['PING'])
    source = source.replace('STATUS_LINE', '"%s"' % table['STATUS'])
    source = source.replace('FASTBOOT_LINE', '"%s"' % table['REBOOT-FASTBOOT'])
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / 'control_test.c'
    path.write_text(source)
    print('staged header:', staged)
    for verb, line in table.items():
        print('  frame %-16s %s' % (verb, line))
    build = subprocess.run(
        ['clang', '-std=c11', '-O1', '-g', '-Wall', '-Wextra', '-Werror',
         '-I' + str(staged.parent), str(path), '-o', str(OUT / 'control_test')],
        capture_output=True, text=True)
    if build.returncode:
        print(build.stdout + build.stderr)
        return 1
    run = subprocess.run([str(OUT / 'control_test')], capture_output=True, text=True)
    print(run.stdout + run.stderr, end='')
    return run.returncode


if __name__ == '__main__':
    sys.exit(main())
