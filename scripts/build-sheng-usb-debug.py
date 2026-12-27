#!/usr/bin/env python3
"""Build libQcomXnuUsbDebug.a for sheng from the pinned QcomXnuUsbDebug module.

The submodule stays byte-identical. A staging copy under build/sheng-usb-debug/src
receives the sheng board profile and the small, asserted set of sheng adaptations
(the boot CPU symbol, the owner predicates, the screen summary and one cached
DWC3 snapshot). The five transport units then compile with the real
pexpert/pe_kprintf.o compile record of the kernel being built, so the archive
matches its ARM64e, 16 KiB page and SDK flags instead of guessed ones.

The archive is force-loaded by scripts/build-xnu-4k-baseline.sh only when
CONFIG_XNU_NATIVE_USB_DEBUG=1 and only outside the bootstrap pass.
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

# Copied into tree/scripts by the assembler, like every other build script, so
# ROOT is the assembly tree and kits/sheng links the device package directory.
ROOT = Path(__file__).resolve().parents[1]
DEVICE = Path(os.environ.get('UNIXNU_DEVICE') or
              ((ROOT / 'kits/sheng').resolve().parent if (ROOT / 'kits/sheng').exists() else ROOT))
MODULE = DEVICE / 'drivers' / 'QcomXnuUsbDebug'
OUT = ROOT / 'build' / 'sheng-usb-debug'
SRC = OUT / 'src'
RECORD = ROOT / 'build/xnu/ios-obj/DEVELOPMENT_ARM64_BCM2837/pexpert/DEVELOPMENT/pe_kprintf.o.json'
# drivers/QcomXnuUsbDebug 83be5782ad7227d7d245862ce1ae3272cae14242: the generic
# transport before the fuxi-only control, diagnostic-step and reset layers.
PINNED = '83be5782ad7227d7d245862ce1ae3272cae14242'
UNITS = ('kernel/QcomXnuUsbDebug.c', 'kernel/QcomUsbScreenshot.c',
         'usb/Dwc3.c', 'soc/QcomUsbQualify.c', 'soc/QcomUsbDmaDomain.c')
ALLOWED_IMPORTS = {
    '_PE_parse_boot_argn', '_PE_halt_restart', '_cpu_number', '_boot_cpu_id',
    '_ml_io_map', '_ml_static_vtop', '___stack_chk_guard', '___stack_chk_fail',
    '_bzero', '_memcpy', '_memset',
    # The native controller's stage word, so the screen can say whether
    # drivers/QcomDwc3 ran on this boot (it refuses one shared with CDC).
    '_native_usb_stats',
    # XNU's own timebase, so the heartbeat can print the counter in the same
    # units the rest of the kernel schedules in (see sheng_clock_report).
    '_absolutetime_to_nanoseconds',
    # Serial reboot-fastboot: the board's tested PMIC/PSCI reset and the
    # shutdown of the inherited hypervisor watchdog (package/BootReset.c).
    '_boot_reset_bootloader', '_boot_reset_watchdog_disable',
}
PUBLIC_EXPORTS = {name: '_qcom_usb_debug_' + name for name in (
    'init', 'write', 'putc', 'poll', 'panic_prepare', 'panic_drain', 'stop',
    'get_status', 'claimed', 'owns_usb', 'describe', 'screen_state',
    'poll_ex', 'status_snapshot', 'worker_publish', 'worker_snapshot',
    'heartbeat', 'note_step', 'cold_prepare')}

# The cached-state summary the board boot screen renders. No MMIO, no printf and
# no allocation: the poll path keeps native.snapshot current, so a screen update
# is safe from the timer context while another CPU holds the transport.
SUMMARY = r'''/* sheng: lock-free status summary for the board boot screen. No MMIO, no

 * printf, no allocation and no transport lock: the screen thread may run on any
 * CPU, so this reads the fields the owning context publishes and prints "N/A"
 * for a register that was never read. */
static char *sheng_text(char *to, const char *text)
{
    while (*text) *to++ = *text++;
    return to;
}
static char *sheng_number(char *to, uint64_t value)
{
    char digits[20];
    unsigned int n = 0;
    do { digits[n++] = (char)('0' + value % 10u); value /= 10u; } while (value);
    while (n) *to++ = digits[--n];
    return to;
}
static char *sheng_unsigned(char *to, const char *name, uint64_t value)
{
    return sheng_number(sheng_text(to, name), value);
}
static char *sheng_signed(char *to, const char *name, int value)
{
    to = sheng_text(to, name);
    if (value < 0) {
        *to++ = '-';
        return sheng_number(to, (uint64_t)(-(int64_t)value));
    }
    return sheng_number(to, (uint64_t)value);
}
static char *sheng_hex32_value(char *to, uint32_t value)
{
    static const char digits[] = "0123456789abcdef";
    int shift;
    for (shift = 28; shift >= 0; shift -= 4) *to++ = digits[(value >> shift) & 15u];
    return to;
}
static char *sheng_hex32(char *to, const char *name, uint32_t value)
{
    return sheng_hex32_value(sheng_text(to, name), value);
}
static char *sheng_known_number(char *to, const char *name, int known, uint64_t value)
{
    to = sheng_text(to, name);
    return known ? sheng_number(to, value) : sheng_text(to, "N/A");
}
static char *sheng_known_hex32(char *to, const char *name, int known, uint32_t value)
{
    to = sheng_text(to, name);
    return known ? sheng_hex32_value(to, value) : sheng_text(to, "N/A");
}
static const char *sheng_phase_name(unsigned int phase)
{
    static const char *const names[] = {
        "NOT_INIT", "DISABLED", "INSPECT", "WAIT_PWR", "PREPARING",
        "ACTIVE", "REFUSED", "IO_FAILED", "STOPPED"
    };
    return phase < sizeof(names) / sizeof(names[0]) ? names[phase] : "UNKNOWN";
}
/* The worker publishes after every tick; the screen reads at its own pace. Each
 * field is a single aligned word, so a reader can never see half a value. */
static qcom_usb_worker_report sheng_worker;
void qcom_usb_debug_worker_publish(const qcom_usb_worker_report *report)
{
    if (!report) return;
    __atomic_store_n(&sheng_worker.state, report->state, __ATOMIC_RELAXED);
    __atomic_store_n(&sheng_worker.start_result, report->start_result, __ATOMIC_RELAXED);
    __atomic_store_n(&sheng_worker.cpu_before_bind, report->cpu_before_bind, __ATOMIC_RELAXED);
    __atomic_store_n(&sheng_worker.cpu_after_bind, report->cpu_after_bind, __ATOMIC_RELAXED);
    __atomic_store_n(&sheng_worker.boot_cpu, report->boot_cpu, __ATOMIC_RELAXED);
    __atomic_store_n(&sheng_worker.bound, report->bound, __ATOMIC_RELAXED);
    __atomic_store_n(&sheng_worker.phase_seen, report->phase_seen, __ATOMIC_RELAXED);
    __atomic_store_n(&sheng_worker.last_error, report->last_error, __ATOMIC_RELAXED);
    __atomic_store_n(&sheng_worker.ticks, report->ticks, __ATOMIC_RELAXED);
    __atomic_store_n(&sheng_worker.poll_ok, report->poll_ok, __ATOMIC_RELAXED);
    __atomic_store_n(&sheng_worker.poll_busy, report->poll_busy, __ATOMIC_RELAXED);
    __atomic_store_n(&sheng_worker.wrong_cpu, report->wrong_cpu, __ATOMIC_RELAXED);
    __atomic_store_n(&sheng_worker.status_valid, report->status_valid, __ATOMIC_RELAXED);
    __atomic_store_n(&sheng_worker.last_tick_ms, report->last_tick_ms, __ATOMIC_RELAXED);
    __atomic_store_n(&sheng_worker.max_gap_ms, report->max_gap_ms, __ATOMIC_RELAXED);
}
int qcom_usb_debug_worker_snapshot(qcom_usb_worker_report *report)
{
    if (!report) return QCOM_USB_SNAPSHOT_BAD_ARGUMENT;
    report->state = __atomic_load_n(&sheng_worker.state, __ATOMIC_RELAXED);
    report->start_result = __atomic_load_n(&sheng_worker.start_result, __ATOMIC_RELAXED);
    report->cpu_before_bind = __atomic_load_n(&sheng_worker.cpu_before_bind, __ATOMIC_RELAXED);
    report->cpu_after_bind = __atomic_load_n(&sheng_worker.cpu_after_bind, __ATOMIC_RELAXED);
    report->boot_cpu = __atomic_load_n(&sheng_worker.boot_cpu, __ATOMIC_RELAXED);
    report->bound = __atomic_load_n(&sheng_worker.bound, __ATOMIC_RELAXED);
    report->phase_seen = __atomic_load_n(&sheng_worker.phase_seen, __ATOMIC_RELAXED);
    report->last_error = __atomic_load_n(&sheng_worker.last_error, __ATOMIC_RELAXED);
    report->ticks = __atomic_load_n(&sheng_worker.ticks, __ATOMIC_RELAXED);
    report->poll_ok = __atomic_load_n(&sheng_worker.poll_ok, __ATOMIC_RELAXED);
    report->poll_busy = __atomic_load_n(&sheng_worker.poll_busy, __ATOMIC_RELAXED);
    report->wrong_cpu = __atomic_load_n(&sheng_worker.wrong_cpu, __ATOMIC_RELAXED);
    report->status_valid = __atomic_load_n(&sheng_worker.status_valid, __ATOMIC_RELAXED);
    report->last_tick_ms = __atomic_load_n(&sheng_worker.last_tick_ms, __ATOMIC_RELAXED);
    report->max_gap_ms = __atomic_load_n(&sheng_worker.max_gap_ms, __ATOMIC_RELAXED);
    return QCOM_USB_SNAPSHOT_OK;
}
/* A boot progress marker that a scheduler-lock path can afford: one store, no
 * MMIO, no storage and no console. The worker's heartbeat carries the value, so
 * a machine that stops inside the lock still shows the last step it reached. */
void qcom_usb_debug_note_step(unsigned int step)
{
    __atomic_store_n(&native.boot_step, step, __ATOMIC_RELAXED);
}
/* sheng: periodic heartbeat on the debug console, produced by the worker rather
 * than by a log writer, so it keeps arriving when nothing else prints. A beat
 * that keeps coming while the log is silent means the machine and the transport
 * are alive; a beat that stops with the log means both stopped. Opt in with
 * cdc-heartbeat=<seconds>. */
/* sheng: XNU's own timebase beside the transport's. counter()/counter_frequency
 * and absolutetime_to_nanoseconds() are two readings of the same counter: the
 * capture of 2026-12-26 saw one beat every 0.15 s of host wall time against a
 * nominal second, so at least one of the two disagrees with the hardware by a
 * factor of 6.8. Both numbers on one line, once, settle which one it is. The
 * heartbeat reports both scales (t and tn) until that is answered. */
#include <kern/clock.h>
static uint64_t sheng_nanoseconds(uint64_t abstime)
{
    uint64_t nanoseconds = 0;
    absolutetime_to_nanoseconds(abstime, &nanoseconds);
    return nanoseconds;
}
static unsigned int sheng_clock_reported;
static void sheng_clock_report(void)
{
    uint64_t sample = UINT64_C(1) << 24;
    uint64_t nanoseconds = sheng_nanoseconds(sample);
    char line[160], *p = line;
    if (__atomic_exchange_n(&sheng_clock_reported, 1u, __ATOMIC_RELAXED)) return;
    p = sheng_unsigned(p, "CDC CLOCK cntfrq=", native.status.counter_frequency);
    if (!nanoseconds) {
        p = sheng_text(p, " xnu_hz=N/A\n");
        (void)mirror_line_out(line, (unsigned int)(p - line));
        return;
    }
    p = sheng_unsigned(p, " xnu_hz=", (sample * 1000000000u) / nanoseconds);
    p = sheng_unsigned(p, " mono_ms=", sheng_nanoseconds(counter()) / 1000000u);
    *p++ = '\n';
    (void)mirror_line_out(line, (unsigned int)(p - line));
}
/* The fraction of a second is written with all three digits: "t=551.096" must
 * not arrive as "t=551.96", which reads as 551.96 s to a person and parses as
 * such to any tool that compares it with tn= milliseconds. */
static char *sheng_fraction3(char *p, unsigned int value)
{
    value %= 1000u;
    *p++ = (char)('0' + value / 100u);
    *p++ = (char)('0' + (value / 10u) % 10u);
    *p++ = (char)('0' + value % 10u);
    return p;
}
static unsigned int sheng_hb_state, sheng_hb_interval;
static uint64_t sheng_hb_last, sheng_hb_beats;
void qcom_usb_debug_heartbeat(uint64_t worker_tick, unsigned int cpu)
{
    uint64_t now, frequency, scale;
    char line[192], *p = line;
    if (!sheng_hb_state) {
        unsigned int seconds = 0;
        if (!PE_parse_boot_argn("cdc-heartbeat", &seconds, sizeof seconds) || !seconds) {
            sheng_hb_state = 1;
        } else {
            sheng_hb_interval = seconds > 3600u ? 3600u : seconds;
            sheng_hb_state = 2;
        }
    }
    if (sheng_hb_state != 2) return;
    sheng_clock_report();
    frequency = native.status.counter_frequency;
    if (!frequency) return;
    now = counter();
    if (!sheng_hb_last) { sheng_hb_last = now; return; }
    if (now - sheng_hb_last < (uint64_t)sheng_hb_interval * frequency) return;
    sheng_hb_last = now;
    sheng_hb_beats++;
    scale = frequency / 1000u ? frequency / 1000u : 1u;
    p = sheng_text(p, "[hb] t=");
    p = sheng_number(p, now / frequency);
    *p++ = '.';
    p = sheng_fraction3(p, (unsigned int)((now % frequency) / scale));
    p = sheng_unsigned(p, " tn=", sheng_nanoseconds(now) / 1000000u);
    p = sheng_unsigned(p, " tick=", worker_tick);
    p = sheng_unsigned(p, " beat=", sheng_hb_beats);
    p = sheng_unsigned(p, " cpu=", cpu);
    p = sheng_unsigned(p, " poll=", native.status.poll_calls);
    p = sheng_unsigned(p, " step=", __atomic_load_n(&native.boot_step, __ATOMIC_RELAXED));
    p = sheng_unsigned(p, " dtr=", native.snapshot.dtr);
    p = sheng_unsigned(p, " cfg=", native.snapshot.configured);
    p = sheng_unsigned(p, " pnd=", soc_usb_buffer_pending(&usb_log_buffer));
    p = sheng_unsigned(p, " tx=", native.core_initialized ? dwc3_queued(native.core) : 0);
    p = sheng_unsigned(p, " ovf=", soc_usb_buffer_dropped(&usb_log_buffer));
    p = sheng_unsigned(p, " ctn=", __atomic_load_n(&usb_log_buffer.contended, __ATOMIC_RELAXED));
    /* mll is what the line assembler could not place, mrt the refusals it
     * retried. Both zero means no line was ever split or lost. ip counts the
     * polls a log write itself performed, so it can be told apart from the
     * worker's own loop. */
    p = sheng_unsigned(p, " mll=", __atomic_load_n(&mirror_lost, __ATOMIC_RELAXED));
    p = sheng_unsigned(p, " mrt=", __atomic_load_n(&mirror_retried, __ATOMIC_RELAXED));
    p = sheng_unsigned(p, " ip=", __atomic_load_n(&mirror_inline_polls, __ATOMIC_RELAXED));
    p = sheng_unsigned(p, " io=", native.status.io_failed);
    *p++ = '\n';
    (void)mirror_line_out(line, (unsigned int)(p - line));
}
int qcom_usb_debug_status_snapshot(struct qcom_usb_debug_status *status)
{
    uint64_t flags;
    int why;
    if (!status) return QCOM_USB_SNAPSHOT_BAD_ARGUMENT;
    why = acquire_why(&flags);
    if (why != QCOM_USB_SNAPSHOT_OK) return why;
    buffer_status_owned();
    bytes_copy(status, &native.status, sizeof(*status));
    release(flags);
    return QCOM_USB_SNAPSHOT_OK;
}
/* Which completion signal the cold attempt actually saw: bit0 CFG_GDSCR
 * POWER_UP_COMPLETE, bit1 GDSCR status, both, or 0 for neither. */
volatile unsigned int qcom_usb_debug_cold_wait;
/* Which branch clock the cold sequence last touched, what the register said
 * before the enable and after the bounded wait, and how many 1 ms waits it
 * took to leave CLK_OFF. A CBCR that stays gated then names its own index,
 * offset and values on the screen, so a failure is a measurement. */
volatile unsigned int qcom_usb_debug_cold_cbcr_index;
volatile unsigned int qcom_usb_debug_cold_cbcr_offset;
volatile unsigned int qcom_usb_debug_cold_cbcr_before;
volatile unsigned int qcom_usb_debug_cold_cbcr_after;
volatile unsigned int qcom_usb_debug_cold_cbcr_waits;
/* drivers/QcomDwc3's stage word: [0] is the last stage it reached, and -12
 * is the one-owner refusal it takes on a CDC boot. Reading it proves whether
 * the native driver ran at all on this boot. */
extern volatile unsigned int native_usb_stats[54];

/* Path B: the board did not leave a powered controller behind.
 *
 * A slot boot stops the USB power domain, so QcomUsbInspectInherited() refuses
 * with QusbPowerDomainOff and init() parks in WAIT_POWER. The console tee keeps
 * filling the ring while that is true, so the early log is not lost; what is
 * missing is a caller that can power the domain once the board is up and then
 * re-run the same sequence. This is that caller.
 *
 * The rule that makes it safe: only a domain that is still collapsed may be
 * written. Collapsed means no completion bit is up, so the core is unclocked
 * and the firmware's DMA cannot still be running -- which is precisely what the
 * inherited check demands. If the domain is already powered, then this
 * transport did not power it: somebody else, the native USB driver, did, and
 * the only correct action is to leave it alone and say so.
 */
#define QCOM_USB_COLD_LEAVE_ALONE 10u
static unsigned int qcom_usb_debug_cold_attempts;

/* The GCC state as it is now, read straight from the mapping init made. The
 * inherited snapshot in native.inherited is what init saw once, and after a cold
 * attempt that is history; judging the live power tree from it is exactly how a
 * powered domain still looks collapsed. No status field is written here, so a
 * screen refresh cannot change what the transport believes. */
static int sheng_live32(QUSB_U32 offset, QUSB_U32 *value)
{
    if (!native.gcc_va || !value) return 0;
    *value = *(volatile uint32_t *)(uintptr_t)(native.gcc_va + offset);
    return 1;
}

int qcom_usb_debug_describe(char *out, unsigned int capacity)
{
    char *p = out;
    unsigned int i, enabled = 0, gated = 0;
    int inherited = __atomic_load_n(&native.inherited_valid, __ATOMIC_ACQUIRE) ? 1 : 0;
    int snapshot = __atomic_load_n(&native.snapshot_valid, __ATOMIC_ACQUIRE) ? 1 : 0;
    qcom_usb_worker_report worker;
    if (!out || capacity < 1024u) return 0;
    (void)qcom_usb_debug_worker_snapshot(&worker);
    p = sheng_text(p, "st=");
    p = sheng_number(p, native.status.phase);
    *p++ = ' ';
    p = sheng_text(p, sheng_phase_name(native.status.phase));
    p = sheng_unsigned(p, " err=", native.status.error);
    p = sheng_unsigned(p, " step=", __atomic_load_n(&native.boot_step, __ATOMIC_RELAXED));
    p = sheng_unsigned(p, " cold=", __atomic_load_n(&native.cold_stage, __ATOMIC_RELAXED));
    *p++ = '/';
    p = sheng_number(p, __atomic_load_n(&native.cold_result, __ATOMIC_RELAXED));
    /* cw names the signal that arrived, not merely that something did. */
    p = sheng_unsigned(p, " cw=", __atomic_load_n(&qcom_usb_debug_cold_wait, __ATOMIC_RELAXED));
    p = sheng_unsigned(p, " qcc=", native.status.qcom_result);
    *p++ = '\n';
    p = sheng_unsigned(p, "cb i=", __atomic_load_n(&qcom_usb_debug_cold_cbcr_index, __ATOMIC_RELAXED));
    p = sheng_hex32(p, " off=", __atomic_load_n(&qcom_usb_debug_cold_cbcr_offset, __ATOMIC_RELAXED));
    p = sheng_hex32(p, " pre=", __atomic_load_n(&qcom_usb_debug_cold_cbcr_before, __ATOMIC_RELAXED));
    p = sheng_hex32(p, " post=", __atomic_load_n(&qcom_usb_debug_cold_cbcr_after, __ATOMIC_RELAXED));
    p = sheng_unsigned(p, " w=", __atomic_load_n(&qcom_usb_debug_cold_cbcr_waits, __ATOMIC_RELAXED));
    p = sheng_unsigned(p, " at=", __atomic_load_n(&qcom_usb_debug_cold_attempts, __ATOMIC_RELAXED));
    p = sheng_signed(p, " dwc3=", (int)native_usb_stats[0]);
    *p++ = '\n';
    {
        static const QUSB_U32 live_cbcr[5] = QUD_GCC_CBCR_OFFSETS;
        QUSB_U32 live_gdscr = 0, live_cfg = 0, live_bcr = 0, live_en = 0, live_off = 0;
        int live = sheng_live32(QUD_GCC_GDSCR_OFFSET, &live_gdscr) &&
                   sheng_live32(QUD_GCC_CFG_GDSCR_OFFSET, &live_cfg) &&
                   sheng_live32(QUD_GCC_BCR_OFFSET, &live_bcr);
        for (i = 0; i < 5u && live; i++) {
            QUSB_U32 v = 0;
            if (!sheng_live32(live_cbcr[i], &v)) { live = 0; break; }
            if (v & 1u) live_en |= 1u << i;
            if (v & 0x80000000u) live_off |= 1u << i;
        }
        p = sheng_known_number(p, "live up=", live, (live_cfg >> 16) & 1u);
        p = sheng_known_number(p, " rst=", live, live_bcr & 1u);
        p = sheng_known_hex32(p, " en=", live, live_en);
        p = sheng_known_hex32(p, " off=", live, live_off);
        p = sheng_known_hex32(p, " gd=", live, live_gdscr);
        p = sheng_known_hex32(p, " ccfg=", live, live_cfg);
    }
    *p++ = '\n';
    p = sheng_unsigned(p, "wk st=", worker.state);
    p = sheng_unsigned(p, " cpu=", worker.cpu_before_bind);
    *p++ = '/';
    p = sheng_number(p, worker.cpu_after_bind);
    p = sheng_unsigned(p, " tick=", worker.ticks);
    p = sheng_unsigned(p, " ok=", worker.poll_ok);
    p = sheng_unsigned(p, " busy=", worker.poll_busy);
    p = sheng_unsigned(p, " wc=", worker.wrong_cpu);
    p = sheng_unsigned(p, " gap=", worker.max_gap_ms);
    *p++ = '\n';
    for (i = 0; i < 5u; i++) {
        if (native.inherited.gcc_cbcr[i] & 1u) enabled |= 1u << i;
        /* CLK_OFF is bit 31, the enable bit is bit 0: a voted clock can run
         * with this CPU's enable bit clear, so both are reported apart. */
        if (native.inherited.gcc_cbcr[i] & 0x80000000u) gated |= 1u << i;
    }
    p = sheng_known_number(p, "usb dtr=", snapshot, native.snapshot.dtr);
    p = sheng_known_number(p, " cfg=", snapshot, native.snapshot.configured);
    p = sheng_known_number(p, " ep=", snapshot, native.snapshot.enabled_endpoints);
    p = sheng_unsigned(p, " phy=", native.status.phy_owned);
    p = sheng_unsigned(p, " vbus=", native.status.vbus_owned);
    *p++ = '\n';
    p = sheng_unsigned(p, "log pnd=", soc_usb_buffer_pending(&usb_log_buffer));
    p = sheng_unsigned(p, " tx=", native.core_initialized ? dwc3_queued(native.core) : 0);
    p = sheng_unsigned(p, " ovf=", soc_usb_buffer_dropped(&usb_log_buffer) +
                                    (native.core_initialized ? dwc3_dropped(native.core) : 0));
    p = sheng_unsigned(p, " ctn=", __atomic_load_n(&usb_log_buffer.contended, __ATOMIC_RELAXED));
    p = sheng_unsigned(p, " mll=", __atomic_load_n(&mirror_lost, __ATOMIC_RELAXED));
    p = sheng_unsigned(p, " mrt=", __atomic_load_n(&mirror_retried, __ATOMIC_RELAXED));
    p = sheng_unsigned(p, " io=", native.status.io_failed);
    p = sheng_unsigned(p, " poll=", native.status.poll_calls);
    *p++ = '\n';
    p = sheng_unsigned(p, "smmu dom=", native.status.domain_result);
    p = sheng_unsigned(p, " bank=", native.status.domain_bank);
    p = sheng_unsigned(p, " slot=", native.status.domain_slot);
    p = sheng_unsigned(p, " asid=", native.status.domain_asid);
    p = sheng_unsigned(p, " lease=", native.status.dma_lease_active);
    *p++ = '\n';
    *p = 0;
    return (int)(p - out);
}
/* sheng: the serial reboot-fastboot command. Disarm the inherited hypervisor
 * watchdog first, because nothing pings it once this kernel is gone and a bite
 * would take the tablet straight back out of the fastboot session it just
 * entered; then let package/BootReset.c write and verify the bootloader
 * reboot-reason cell and issue PSCI SYSTEM_RESET. Returns only when a step
 * refused (text says which). */
extern int boot_reset_bootloader(char *text, unsigned int capacity);
extern int boot_reset_watchdog_disable(void);
static int qcom_usb_sheng_fastboot(char *text, unsigned int capacity)
{
    (void)boot_reset_watchdog_disable();
    return boot_reset_bootloader(text, capacity);
}
int qcom_usb_debug_claimed(void)
{
    return __atomic_load_n(&usb_claimed, __ATOMIC_ACQUIRE) ? 1 : 0;
}
int qcom_usb_debug_owns_usb(void)
{
    unsigned int phase = native.status.phase;
    return phase == QCOM_USB_DEBUG_INSPECTING || phase == QCOM_USB_DEBUG_WAIT_POWER ||
           phase == QCOM_USB_DEBUG_PREPARING || phase == QCOM_USB_DEBUG_ACTIVE ||
           phase == QCOM_USB_DEBUG_IO_FAILED;
}
/* The one word the boot screen's colour block needs: the phase, with a transport
 * that still polls but has already failed I/O reported as IO_FAILED rather than
 * ACTIVE, so a dead link never shows green. */
int qcom_usb_debug_screen_state(void)
{
    unsigned int phase = __atomic_load_n(&native.status.phase, __ATOMIC_RELAXED);
    if (phase == QCOM_USB_DEBUG_ACTIVE &&
        __atomic_load_n(&native.status.io_failed, __ATOMIC_RELAXED))
        return QCOM_USB_DEBUG_IO_FAILED;
    return (int)phase;
}
/* sheng: a slot boot leaves the USB GDSC collapsed, and QcomUsbInspectInherited
 * refuses before touching the core. OPT-IN only (cdc-cold-bringup=1), because a
 * collapsed domain means the RPMh rail behind it may also be off: writing GCC
 * then reads back, but the core may never answer, and this must not become a
 * silent path that powers up a controller nobody voted for. The sequence is the
 * one the board already runs in drivers/QcomDwc3/QcomDwc3.cpp:gdsc() and
 * clocksAndResets(): clear GDSCR.SW_COLLAPSE, keep RETAIN_FF_ENABLE, wait for
 * CFG_GDSCR.POWER_UP_COMPLETE (bit 16, the field the live GDSC driver uses),
 * require the block reset released and no branch clock gated off, then require
 * the DWC3 to read back as a DEVICE controller. A collapsed domain is also the
 * proof the pinned code asks for: an unclocked core cannot still be running the
 * firmware's DMA. Nothing here skips the halt, the SMMU lease or the domain. */
/* sheng: the pinned physical_write() denies every GCC address -- its policy
 * allows only the DWC3 and SMMU windows, which is why the cold path reported
 * stage 4 result 2 (CALLBACK_RANGE_FAILED) on a slot boot. This writer is the
 * narrow exception the cold path needs: it reaches the GDSC and the five USB
 * branch clocks and nothing else, it is only called while the caller has
 * already proved the domain is still collapsed, and it writes the same bit
 * pattern the board driver writes. A gated branch clock is enabled by its
 * ENABLE bit alone: no parent RCG, PLL, reset, PMIC or rail is touched here. */
static int cold_gcc_allowed(unsigned int offset)
{
    static const QUSB_U32 cbcr_offsets[] = QUD_GCC_CBCR_OFFSETS;
    unsigned int i;
    if (offset == QUD_GCC_GDSCR_OFFSET || offset == QUD_GCC_BCR_OFFSET) return 1;
    /* USB30_PRIM master and UTMI RCG, command and config halves. */
    if (offset == 0x3902cu || offset == 0x39030u || offset == 0x39044u || offset == 0x39048u) return 1;
    for (i = 0; i < 5u; i++) {
        if (offset == cbcr_offsets[i]) return 1;
    }
    return 0;
}
static int cold_gcc_write(unsigned int offset, QUSB_U32 value)
{
    volatile uint32_t *p;
    int allowed = cold_gcc_allowed(offset);
    if (!allowed || !native.gcc_va || (offset & 3u)) {
        native.status.io_failed = 1;
        native.status.error = QCOM_USB_DEBUG_CALLBACK_RANGE_FAILED;
        return 0;
    }
    p = (volatile uint32_t *)(uintptr_t)(native.gcc_va + offset);
    barrier(0);
    *p = value;
    barrier(0);
    return 1;
}
/* One root clock generator, the way drivers/QcomDwc3/QcomDwc3.cpp:rcg() drives
 * it: config half first, then the command half's update bit, then wait for that
 * bit to self-clear. A branch clock whose RCG never updates keeps CLK_OFF set,
 * which is exactly the off=0000001f this path now has to clear. */
static int cold_gcc_rcg(QUSB_U32 cmd, QUSB_U32 config)
{
    QUSB_U32 value = 0;
    unsigned int spin;
    if (!physical_read(0, QUSB_GCC_BASE + cmd + 4u, &value)) return 0;
    if (!cold_gcc_write(cmd + 4u, (value & ~0x71fu) | config)) return 0;
    barrier(0);
    if (!physical_read(0, QUSB_GCC_BASE + cmd, &value)) return 0;
    if (!cold_gcc_write(cmd, value | 1u)) return 0;
    for (spin = 0; spin < 20u; spin++) {
        if (!physical_read(0, QUSB_GCC_BASE + cmd, &value)) return 0;
        if (!(value & 1u)) return 1;
        delay_us(0, 10);
    }
    return 0;
}
/* After the GDSC the clocks still need a source: pulse the core block reset,
 * point the master RCG at GPLL0 half-divider 5 (200 MHz) and the mock UTMI RCG
 * at XO (19.2 MHz). No rail, PMIC or PLL register is touched. */
static int cold_gcc_clocks(void)
{
    QUSB_U32 bcr = 0;
    if (!physical_read(0, QUSB_GCC_BASE + QUD_GCC_BCR_OFFSET, &bcr)) return 0;
    if (!cold_gcc_write(QUD_GCC_BCR_OFFSET, bcr | 1u)) return 0;
    barrier(0);
    delay_us(0, 20);
    if (!cold_gcc_write(QUD_GCC_BCR_OFFSET, bcr & ~1u)) return 0;
    barrier(0);
    if (!cold_gcc_rcg(0x3902cu, (1u << 8) | 5u)) return 0;
    if (!cold_gcc_rcg(0x39044u, 0u)) return 0;
    return 1;
}
int qcom_usb_debug_cold_prepare(void)
{
    QUSB_U32 gdscr = 0, cfg = 0, bcr = 0, id = 0, gctl = 0;
    uint64_t start, ticks;
    unsigned int i, seen = 0;
    int permitted = 0;
    if (!PE_parse_boot_argn("cdc-cold-bringup", &permitted, sizeof permitted) || permitted != 1) {
        __atomic_store_n(&native.cold_stage, 1u, __ATOMIC_RELAXED);
        return 0;
    }
    __atomic_store_n(&native.cold_stage, 2u, __ATOMIC_RELAXED);
    if (!physical_read(0, QUSB_GCC_BASE + QUD_GCC_GDSCR_OFFSET, &gdscr) ||
        !physical_read(0, QUSB_GCC_BASE + QUD_GCC_CFG_GDSCR_OFFSET, &cfg) ||
        !physical_read(0, QUSB_GCC_BASE + QUD_GCC_BCR_OFFSET, &bcr)) {
        __atomic_store_n(&native.cold_result, 1u, __ATOMIC_RELAXED);
        return 0;
    }
    if (!(gdscr & 1u)) {
        /* Another owner already brought the domain up; taking it over here
         * would be exactly the race the inherited check refuses. */
        __atomic_store_n(&native.cold_stage, 3u, __ATOMIC_RELAXED);
        return 0;
    }
    __atomic_store_n(&native.cold_stage, 4u, __ATOMIC_RELAXED);
    if (!cold_gcc_write(QUD_GCC_GDSCR_OFFSET, (gdscr & ~1u) | (1u << 11))) {
        __atomic_store_n(&native.cold_result, 2u, __ATOMIC_RELAXED);
        return 0;
    }
    start = counter();
    ticks = native.status.counter_frequency / 10u;
    for (;;) {
        /* This GDSC reports completion in two places. The board driver waits
         * for GDSCR bit31 after clearing SW_COLLAPSE (QcomDwc3.cpp:gdsc), and
         * the pinned inherited check requires CFG_GDSCR bit16. Accept whichever
         * arrives and record which, so a boot that only ever sees bit31 is
         * explained by the log instead of looking like a dead domain. */
        if (!physical_read(0, QUSB_GCC_BASE + QUD_GCC_CFG_GDSCR_OFFSET, &cfg) ||
            !physical_read(0, QUSB_GCC_BASE + QUD_GCC_GDSCR_OFFSET, &gdscr)) {
            __atomic_store_n(&native.cold_result, 3u, __ATOMIC_RELAXED);
            return 0;
        }
        seen = (cfg & (1u << 16) ? 1u : 0u) | ((gdscr & 0x80000000u) ? 2u : 0u);
        if (seen) break;
        if (counter() - start > ticks) {
            __atomic_store_n(&native.cold_result, 4u, __ATOMIC_RELAXED);
            return 0;
        }
        delay_us(0, 100);
    }
    __atomic_store_n(&qcom_usb_debug_cold_wait, seen, __ATOMIC_RELAXED);
    __atomic_store_n(&native.cold_stage, 5u, __ATOMIC_RELAXED);
    /* Result 11 names the new step: the block reset or an RCG update failed, so
     * the branch clocks below would never leave CLK_OFF. */
    if (!cold_gcc_clocks()) {
        __atomic_store_n(&native.cold_result, 11u, __ATOMIC_RELAXED);
        return 0;
    }
    if (!physical_read(0, QUSB_GCC_BASE + QUD_GCC_BCR_OFFSET, &bcr) || (bcr & 1u)) {
        __atomic_store_n(&native.cold_result, 5u, __ATOMIC_RELAXED);
        return 0;
    }
    for (i = 0; i < 5u; i++) {
        /* The order drivers/QcomDwc3/QcomDwc3.cpp:clocksAndResets() uses (core
         * branch 0x39088 first) and the bound its branch() applies: an enable
         * read back at once reports a clock that is still starting as gated.
         * Both facts are recorded, so a failure names its register and the value
         * it settled on instead of only saying "gated". */
        static const QUSB_U32 cbcr_order[5] = {0x39088u, 0x39018u, 0x3908cu, 0x39024u, 0x39028u};
        QUSB_U32 before = 0, after = 0;
        unsigned int waits;
        if (!physical_read(0, QUSB_GCC_BASE + cbcr_order[i], &before)) {
            __atomic_store_n(&native.cold_result, 6u, __ATOMIC_RELAXED);
            return 0;
        }
        __atomic_store_n(&qcom_usb_debug_cold_cbcr_index, i, __ATOMIC_RELAXED);
        __atomic_store_n(&qcom_usb_debug_cold_cbcr_offset, cbcr_order[i], __ATOMIC_RELAXED);
        __atomic_store_n(&qcom_usb_debug_cold_cbcr_before, before, __ATOMIC_RELAXED);
        if (before & 0x80000000u) {
            /* Set ENABLE and change nothing else: CLK_OFF is status, not a field
             * to write back. */
            if (!cold_gcc_write(cbcr_order[i], before | 1u)) {
                __atomic_store_n(&native.cold_result, 6u, __ATOMIC_RELAXED);
                return 0;
            }
        }
        after = before;
        for (waits = 0; waits <= 100u; waits++) {
            if (!physical_read(0, QUSB_GCC_BASE + cbcr_order[i], &after)) break;
            if (!(after & 0x80000000u)) break;
            if (waits == 100u) break;
            delay_us(0, 1000);
        }
        __atomic_store_n(&qcom_usb_debug_cold_cbcr_after, after, __ATOMIC_RELAXED);
        __atomic_store_n(&qcom_usb_debug_cold_cbcr_waits, waits, __ATOMIC_RELAXED);
        if (after & 0x80000000u) {
            __atomic_store_n(&native.cold_result, 6u, __ATOMIC_RELAXED);
            return 0;
        }
    }
    __atomic_store_n(&native.cold_stage, 6u, __ATOMIC_RELAXED);
    if (!physical_read(0, QUSB_DWC3_BASE + 0xc120, &id) || !physical_read(0, QUSB_DWC3_BASE + 0xc110, &gctl)) {
        __atomic_store_n(&native.cold_result, 7u, __ATOMIC_RELAXED);
        return 0;
    }
    if ((id & 0xffff0000u) != 0x55330000u && (id & 0xffff0000u) != 0x33310000u) {
        __atomic_store_n(&native.cold_result, 8u, __ATOMIC_RELAXED);
        return 0;
    }
    if (((gctl >> 12) & 3u) != 2u) {
        /* Powered but not a DEVICE controller: the role came from the firmware
         * handoff and this function will not invent one. */
        __atomic_store_n(&native.cold_result, 9u, __ATOMIC_RELAXED);
        return 0;
    }
    __atomic_store_n(&native.cold_stage, 9u, __ATOMIC_RELAXED);
    __atomic_store_n(&native.cold_result, 0u, __ATOMIC_RELAXED);
    return 1;
}
/* Where pid 1 blocks, recorded but not printed.
 *
 * thread_block_reason() runs with the scheduler locked, so it may not print,
 * allocate or touch USB. It stores into this ring instead, and the poll worker
 * prints from a context that may block. Only pid 1 is recorded. Addresses
 * arrive unslid, so the host resolves them against kernel.macho without
 * knowing the KASLR slide.
 *
 * The wait this exists for repeats far faster than one line can be sent: a
 * measured boot entered it about 780 times a second, so printing every record
 * filled 11 MB in 95 s and drowned the console. The worker therefore prints a
 * full record only when the stack changes, plus one P1 HOLD line every few
 * seconds while the same stack keeps coming, and one line when it stops.
 */
#define QCOM_USB_P1_BLOCKS 24u
#define QCOM_USB_P1_FRAMES 6u
#define QCOM_USB_P1_QUIET_SECONDS 5u
#define QCOM_USB_P1_REPORT_CAP 32u
typedef struct {
    uint64_t bt[QCOM_USB_P1_FRAMES];
    uint64_t event;
    uint32_t depth;
    uint32_t reason;
    uint32_t cpu;
    uint32_t serial;
    volatile uint32_t ready;
} qcom_usb_p1_block_record;
static qcom_usb_p1_block_record qcom_usb_p1_blocks[QCOM_USB_P1_BLOCKS];
static volatile unsigned int qcom_usb_p1_next;
static volatile unsigned int qcom_usb_p1_printed;
static uint64_t qcom_usb_p1_last_sig;
static uint64_t qcom_usb_p1_last_emit;
static unsigned int qcom_usb_p1_emitted;
static uint64_t qcom_usb_p1_taken;
static volatile unsigned int qcom_usb_p1_quiet_reported;

void qcom_usb_debug_note_pid1_block(const uint64_t *bt, unsigned int depth,
                                    uint64_t event, unsigned int reason)
{
    qcom_usb_p1_block_record *record;
    unsigned int serial, slot, i;
    if (!bt) return;
    serial = __atomic_add_fetch(&qcom_usb_p1_next, 1u, __ATOMIC_RELAXED);
    slot = (serial - 1u) % QCOM_USB_P1_BLOCKS;
    record = &qcom_usb_p1_blocks[slot];
    __atomic_store_n(&record->ready, 0u, __ATOMIC_RELEASE);
    if (depth > QCOM_USB_P1_FRAMES) depth = QCOM_USB_P1_FRAMES;
    for (i = 0; i < depth; i++) record->bt[i] = bt[i];
    while (i < QCOM_USB_P1_FRAMES) record->bt[i++] = 0;
    record->depth = depth;
    record->event = event;
    record->reason = reason;
    record->cpu = (uint32_t)cpu_number();
    record->serial = serial;
    __atomic_store_n(&record->ready, 1u, __ATOMIC_RELEASE);
}

static char *sheng_hex64_value(char *to, uint64_t value)
{
    static const char digits[] = "0123456789abcdef";
    int shift;
    for (shift = 60; shift >= 0; shift -= 4) *to++ = digits[(value >> shift) & 15u];
    return to;
}

static uint64_t qcom_usb_p1_signature(const qcom_usb_p1_block_record *record)
{
    uint64_t hash = UINT64_C(1469598103934665603);
    unsigned int i;
    hash = (hash ^ record->reason) * UINT64_C(1099511628211);
    hash = (hash ^ record->depth) * UINT64_C(1099511628211);
    for (i = 0; i < record->depth && i < QCOM_USB_P1_FRAMES; i++) {
        uint64_t frame = record->bt[i];
        unsigned int byte;
        for (byte = 0; byte < 8; byte++) {
            hash = (hash ^ ((frame >> (byte * 8)) & 0xffu)) * UINT64_C(1099511628211);
        }
    }
    return hash;
}

static void qcom_usb_p1_emit(const char *prefix, const qcom_usb_p1_block_record *record,
                             unsigned int taken, uint64_t age)
{
    char line[192], *p = line;
    unsigned int i;
    p = sheng_text(p, prefix);
    p = sheng_number(p, record->serial);
    p = sheng_unsigned(p, " cpu=", record->cpu);
    p = sheng_unsigned(p, " why=", record->reason);
    p = sheng_unsigned(p, " taken=", taken);
    p = sheng_unsigned(p, " age_s=", age);
    p = sheng_text(p, " ev=");
    p = sheng_hex64_value(p, record->event);
    for (i = 0; i < record->depth && i < QCOM_USB_P1_FRAMES; i++) {
        p = sheng_text(p, i ? "," : " bt=");
        p = sheng_hex64_value(p, record->bt[i]);
    }
    *p++ = '\n';
    (void)mirror_line_out(line, (unsigned int)(p - line));
}

/* One pass, called from the worker only. Every record pid 1 stored since the
 * last pass is consumed; only a stack that differs from the last reported one
 * is printed in full, so a wait that repeats hundreds of times a second costs
 * one line, not a flood. While the same stack keeps arriving a P1 HOLD line
 * appears every QCOM_USB_P1_QUIET_SECONDS, and when the records stop a last
 * HOLD line says the wait has not moved since then. */
void qcom_usb_debug_p1_drain(void)
{
    unsigned int next = __atomic_load_n(&qcom_usb_p1_next, __ATOMIC_ACQUIRE);
    unsigned int printed = __atomic_load_n(&qcom_usb_p1_printed, __ATOMIC_RELAXED);
    const qcom_usb_p1_block_record *newest = 0;
    uint64_t frequency = native.status.counter_frequency;
    unsigned int consumed = 0;
    while (printed < next) {
        qcom_usb_p1_block_record *record = &qcom_usb_p1_blocks[printed % QCOM_USB_P1_BLOCKS];
        unsigned int serial = __atomic_load_n(&record->serial, __ATOMIC_ACQUIRE);
        if (__atomic_load_n(&record->ready, __ATOMIC_ACQUIRE) != 1u) break;
        if (serial != printed + 1u) {
            /* The slot was overwritten before it could be read; skip to the
             * newest record instead of stalling the reader for ever. */
            printed = next - 1u;
            continue;
        }
        newest = record;
        printed++;
        consumed++;
    }
    if (printed > __atomic_load_n(&qcom_usb_p1_printed, __ATOMIC_RELAXED)) {
        __atomic_store_n(&qcom_usb_p1_printed, printed, __ATOMIC_RELAXED);
    }
    if (!frequency) return;
    qcom_usb_p1_taken += consumed;
    if (newest) {
        uint64_t age = (counter() - qcom_usb_p1_last_emit) / frequency;
        uint64_t sig = qcom_usb_p1_signature(newest);
        if (sig != qcom_usb_p1_last_sig && qcom_usb_p1_emitted < QCOM_USB_P1_REPORT_CAP) {
            qcom_usb_p1_emit("P1 BLOCK n=", newest, (unsigned int)qcom_usb_p1_taken, age);
            qcom_usb_p1_last_sig = sig;
            qcom_usb_p1_emitted++;
            qcom_usb_p1_last_emit = counter();
            __atomic_store_n(&qcom_usb_p1_quiet_reported, 0u, __ATOMIC_RELAXED);
        } else if (age >= QCOM_USB_P1_QUIET_SECONDS) {
            qcom_usb_p1_emit("P1 HOLD n=", newest, (unsigned int)qcom_usb_p1_taken, age);
            qcom_usb_p1_last_emit = counter();
        }
        return;
    }
    if (!printed) return;
    if (!__atomic_load_n(&qcom_usb_p1_quiet_reported, __ATOMIC_ACQUIRE) &&
        (counter() - qcom_usb_p1_last_emit) / frequency >= QCOM_USB_P1_QUIET_SECONDS) {
        const qcom_usb_p1_block_record *last = &qcom_usb_p1_blocks[(printed - 1u) % QCOM_USB_P1_BLOCKS];
        qcom_usb_p1_emit("P1 HOLD n=", last, (unsigned int)qcom_usb_p1_taken,
                         (counter() - qcom_usb_p1_last_emit) / frequency);
        __atomic_store_n(&qcom_usb_p1_quiet_reported, 1u, __ATOMIC_RELEASE);
    }
}
'''

# Each edit must match exactly once; a moved anchor stops the build instead of
# silently producing a transport without the sheng behaviour.
# The console mirror: one assembled line per ring append. See the comment
# inside the block for why a byte-at-a-time append tore lines apart.
MIRROR = r'''/* sheng: one line, one ring append.
 *
 * Two console mirrors feed this ring: the byte-at-a-time putc path that
 * kprintf tees, and the whole-line path boot_progress_stage calls. While each
 * byte was its own call, the ring's non-spinning guard dropped whichever byte
 * found another producer inside it, so a line could arrive as 'r' followed by
 * the next producer's whole line -- the 'r[bp] ...' / 'sume_cluster_pow[bp]'
 * corruption of the first hardware capture, with ctn= counting every refused
 * byte. A line is now assembled here and reaches the ring as a single
 * soc_usb_buffer_write, which no other producer can split.
 *
 * Neither lock blocks: both give up after a bounded number of yields and count
 * what they could not write, because these paths also run from IRQ and panic
 * context, where waiting is not an option. */
#define MIRROR_LINE_BYTES 256u
#define MIRROR_TAKE_TRIES 512u
#define MIRROR_APPEND_TRIES 64u
static volatile unsigned int mirror_owner;
static char mirror_line[MIRROR_LINE_BYTES];
static unsigned int mirror_used;
static uint64_t mirror_lost, mirror_retried, mirror_inline_polls;

static int mirror_take(void)
{
    unsigned int expected, tries = MIRROR_TAKE_TRIES;
    for (;;) {
        expected = 0u;
        if (__atomic_compare_exchange_n(&mirror_owner, &expected, 1u, 0,
                                        __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) return 1;
        if (!--tries) return 0;
        __asm__ volatile("yield" ::: "memory");
    }
}
static void mirror_give(void)
{
    __atomic_store_n(&mirror_owner, 0u, __ATOMIC_RELEASE);
}

/* A refused append is transient: the ring guard covers one memcpy, so a
 * bounded retry costs nothing and never spins forever. Growth of the ring's
 * own contended counter is what separates a refusal from a full buffer, and a
 * full buffer is not worth retrying. */
static size_t mirror_append(const void *bytes, size_t count)
{
    uint64_t before;
    size_t accepted;
    unsigned int tries = 0;
    if (!bytes || !count) return 0;
    before = __atomic_load_n(&usb_log_buffer.contended, __ATOMIC_RELAXED);
    accepted = backlog_write(bytes, count);
    while (!accepted && tries++ < MIRROR_APPEND_TRIES &&
           __atomic_load_n(&usb_log_buffer.contended, __ATOMIC_RELAXED) != before) {
        __asm__ volatile("yield" ::: "memory");
        accepted = backlog_write(bytes, count);
    }
    if (tries) __atomic_fetch_add(&mirror_retried, tries, __ATOMIC_RELAXED);
    /* Only what contention took belongs here; a full buffer is already in the
     * ring's own overflow count and must not be counted twice. */
    if (!accepted && __atomic_load_n(&usb_log_buffer.contended, __ATOMIC_RELAXED) != before)
        __atomic_fetch_add(&mirror_lost, count, __ATOMIC_RELAXED);
    return accepted;
}
/* Lock held: emit the partial line, or nothing when there is none. */
static void mirror_flush_locked(void)
{
    unsigned int n = mirror_used;
    mirror_used = 0;
    if (n) (void)mirror_append(mirror_line, n);
}
/* A whole line from a producer with no poll duty of its own, such as the
 * heartbeat, the clock report or the screen description. Taking the assembler
 * keeps a partial kprintf line from being split by it. */
static void mirror_line_out(const char *bytes, unsigned int count)
{
    if (!bytes || !count) return;
    if (!mirror_take()) { __atomic_fetch_add(&mirror_lost, count, __ATOMIC_RELAXED); return; }
    mirror_flush_locked();
    (void)mirror_append(bytes, count);
    mirror_give();
}
/* Flush what the kprintf mirror still holds. Called from the paths that must
 * not leave a partial line behind: the drain a reset waits on, and the stop the
 * console reaches before it goes quiet. */
static void mirror_flush(void)
{
    if (!mirror_take()) return;
    mirror_flush_locked();
    mirror_give();
}
/* Panic entry must not wait for a producer, because that producer may be this
 * CPU, interrupted inside the assembler. Taking the guard first keeps the
 * common case exact: another CPU finishes its line and the panic path then owns
 * a clean assembler. Only when the guard stays taken is it assumed to be this
 * CPU, and then the partial line is published unlocked and the guard released,
 * so the drain still has somewhere to write. */
static void mirror_panic_release(void)
{
    unsigned int n;
    if (mirror_take()) {
        mirror_flush_locked();
        mirror_give();
        return;
    }
    n = mirror_used;
    mirror_used = 0;
    if (n) (void)backlog_write(mirror_line, n);
    __atomic_store_n(&mirror_owner, 0u, __ATOMIC_RELEASE);
}
'''

PUTC = r'''/* The kprintf mirror: assemble one byte, hand the ring one whole line. The
 * public write is called only after the assembler is released, because it
 * owns the inline poll early boot depends on and must not re-enter here. The
 * partial line is copied out before the assembler is released, so the hand
 * off happens exactly once and never duplicates a byte. A line longer than
 * the assembler splits at MIRROR_LINE_BYTES-1 boundaries; that is a line
 * break, never a lost byte. */
void qcom_usb_debug_putc(char c)
{
    char pending[MIRROR_LINE_BYTES];
    unsigned int i, n = 0;
    if (!mirror_take()) { __atomic_fetch_add(&mirror_lost, 1u, __ATOMIC_RELAXED); return; }
    if (mirror_used >= MIRROR_LINE_BYTES - 1u) {
        for (i = 0; i < mirror_used; i++) pending[i] = mirror_line[i];
        n = mirror_used;
        mirror_used = 0;
    }
    mirror_line[mirror_used++] = c;
    if (c == '\n') {
        for (i = 0; i < mirror_used; i++) pending[n + i] = mirror_line[i];
        n += mirror_used;
        mirror_used = 0;
    }
    mirror_give();
    if (n) (void)qcom_usb_debug_write(pending, n);
}
'''

ADAPTATIONS = [
    # The owner flag the boot screen and owns_usb() read.
    (
     'static volatile unsigned int usb_busy;\n',
     
     'static volatile unsigned int usb_busy;\n'
     'static volatile unsigned int usb_claimed;\n'),
    # Control switches, both off unless the boot entry names them.
    (
     '#define CONTROL_PE_RESTART_CPU 1u\n',
     
     '#define CONTROL_PE_RESTART_CPU 1u\n'
     '/* sheng: the control channel is off unless the boot entry asks for it, and the\n'
     ' * reset verb needs a second, separate switch. A console whose only way back is\n'
     ' * an unverified serial reset is not a recovery path. */\n'
     'static int sheng_control_arg = -1, sheng_control_reboot_arg = -1;\n'
     'static int sheng_boot_arg_flag(const char *name)\n'
     '{\n'
     '    int value = 0;\n'
     '    return PE_parse_boot_argn(name, &value, sizeof value) && value == 1;\n'
     '}\n'
     'static int sheng_control_allowed(void)\n'
     '{\n'
     '    if (sheng_control_arg < 0) sheng_control_arg = sheng_boot_arg_flag("cdc-control");\n'
     '    return sheng_control_arg;\n'
     '}\n'
     'static int sheng_control_reboot_allowed(void)\n'
     '{\n'
     '    if (sheng_control_reboot_arg < 0)\n'
     '        sheng_control_reboot_arg = sheng_boot_arg_flag("cdc-control-reboot");\n'
     '    return sheng_control_reboot_arg;\n'
     '}\n'),
    # The guard reports wrong CPU and busy apart, so a refused snapshot
    # is never mistaken for phase 0.
    (
     'static int acquire(uint64_t *saved_daif)\n'
     '{\n'
     '    if (cpu_number() != master_cpu) return 0;\n'
     '    __asm__ volatile("mrs %0, daif\\nmsr daifset, #3" : "=r"(*saved_daif) :: "memory");\n'
     '    if (__atomic_exchange_n(&usb_busy, 1u, __ATOMIC_ACQUIRE)) {\n'
     '        __asm__ volatile("msr daif, %0" :: "r"(*saved_daif) : "memory");\n'
     '        return 0;\n'
     '    }\n'
     '    return 1;\n'
     '}\n',
     
     '/* sheng: the same guard, but it says why it failed. The worker needs that: a\n'
     ' * refused snapshot is not a phase, and reporting one as NOT_INITIALIZED is what\n'
     ' * made the first worker exit before the transport had ever been asked. */\n'
     'static int acquire_why(uint64_t *saved_daif)\n'
     '{\n'
     '    if (cpu_number() != boot_cpu_id) return QCOM_USB_SNAPSHOT_WRONG_CPU;\n'
     '    __asm__ volatile("mrs %0, daif\\nmsr daifset, #3" : "=r"(*saved_daif) :: "memory");\n'
     '    if (__atomic_exchange_n(&usb_busy, 1u, __ATOMIC_ACQUIRE)) {\n'
     '        __asm__ volatile("msr daif, %0" :: "r"(*saved_daif) : "memory");\n'
     '        return QCOM_USB_SNAPSHOT_BUSY;\n'
     '    }\n'
     '    return QCOM_USB_SNAPSHOT_OK;\n'
     '}\n'
     'static int acquire(uint64_t *saved_daif)\n'
     '{\n'
     '    return acquire_why(saved_daif) == QCOM_USB_SNAPSHOT_OK;\n'
     '}\n'),
    # Cached inherited state, DWC3 snapshot, worker step words.
    (
     '    unsigned int deadline_active, deadline_expired, core_initialized;\n'
     '} native;\n',
     
     '    unsigned int deadline_active, deadline_expired, core_initialized;\n'
     '    QUSB_INHERITED inherited;\n'
     '    struct dwc3_snapshot snapshot;\n'
     '    unsigned int inherited_valid, snapshot_valid;\n'
     '    unsigned int boot_step, cold_stage, cold_result;\n'
     '} native;\n'),
    # The reset reply must answer with the verb the host sent.
    (
     'static volatile uint32_t control_reboot_seq, control_reboot_generation;\n',
     
     'static volatile uint32_t control_reboot_seq, control_reboot_generation;\n'
     'static volatile uint32_t control_reboot_verb;\n'),
    # Claim the console as soon as it is asked for; inspect before
    # preparing so the screen can name the stage.
    (
     '    if (!PE_parse_boot_argn("qcom-usb-debug", &enabled, sizeof(enabled)) || enabled != 1) {\n'
     '        native.status.phase = QCOM_USB_DEBUG_DISABLED; goto out;\n'
     '    }\n'
     '    native.status.phase = QCOM_USB_DEBUG_PREPARING;\n',
     
     '    if (!PE_parse_boot_argn("qcom-usb-debug", &enabled, sizeof(enabled)) || enabled != 1) {\n'
     '        native.status.phase = QCOM_USB_DEBUG_DISABLED; goto out;\n'
     '    }\n'
     '    /* The screen draws from the moment the console is asked for, including the\n'
     '     * boots that end in a refusal: that text is the only record a photograph of\n'
     '     * a failed boot can carry, and the backlog keeps everything printed. */\n'
     '    usb_claimed = 1;\n'
     '    native.status.phase = QCOM_USB_DEBUG_INSPECTING;\n'),
    # Publish the inherited registers for the screen.
    (
     '    native.status.qcom_result = (uint32_t)result;\n',
     
     '    native.status.qcom_result = (uint32_t)result;\n'
     '    native.inherited = inherited;\n'
     '    __atomic_store_n(&native.inherited_valid, 1u, __ATOMIC_RELEASE);\n'),
    # A snapshot that ran is a snapshot the screen may show.
    ('    ret = dwc3_poll(native.core, 1);\n    native.status.poll_calls++;',
     '    ret = dwc3_poll(native.core, 1);\n'
     '    native.status.poll_calls++;\n'
     '    if (!(native.status.poll_calls & 31u)) {\n'
     '        dwc3_snapshot(native.core, &native.snapshot);\n'
     '        __atomic_store_n(&native.snapshot_valid, 1u, __ATOMIC_RELEASE);\n'
     '    }'),
    # Take one DWC3 snapshot at the end of enumeration.
    (
     '    diag_checkpoint(QCOM_USB_DEBUG_DIAG_ENUM_DONE);\n',
     
     '    dwc3_snapshot(native.core, &native.snapshot);\n'
     '    __atomic_store_n(&native.snapshot_valid, 1u, __ATOMIC_RELEASE);\n'
     '    diag_checkpoint(QCOM_USB_DEBUG_DIAG_ENUM_DONE);\n'),
    # A collapsed domain waits for power instead of refusing, and only
    # the opt-in cold attempt may change that; the halt and SMMU checks stay.
    (
     "    result = QcomUsbInspectInherited(physical_read, 0, &inherited);\n    native.status.qcom_result = (uint32_t)result;\n    native.inherited = inherited;\n    __atomic_store_n(&native.inherited_valid, 1u, __ATOMIC_RELEASE);\n    if (result != QusbQualified) {\n        /* In particular do not wake a clock-gated old DMA engine: the native\n         * kernel cannot prove ABL's original DMA buffers are still retained. */\n        fail(QCOM_USB_DEBUG_INHERITED_STATE_REFUSED, 0); goto out;\n    }\n",
     "    result = QcomUsbInspectInherited(physical_read, 0, &inherited);\n    native.status.qcom_result = (uint32_t)result;\n    native.inherited = inherited;\n    __atomic_store_n(&native.inherited_valid, 1u, __ATOMIC_RELEASE);\n    if (result != QusbQualified) {\n        int cold = 0;\n        /* A collapsed USB power domain is what a slot boot leaves behind. This\n         * pass runs under the early lock with interrupts masked, so it writes\n         * nothing to GCC. Only a confirmed collapse with the explicit switch may\n         * ask the board thread for power: a read failure, an unknown core, a clock\n         * that stayed gated or a domain somebody already powered keeps its own\n         * first error and is never reset. Park with the claim and the ring. */\n        if (result == QusbPowerDomainOff &&\n            PE_parse_boot_argn(\"cdc-cold-bringup\", &cold, sizeof(cold)) && cold == 1) {\n            native.status.phase = QCOM_USB_DEBUG_WAIT_POWER;\n            native.status.error = QCOM_USB_DEBUG_OK;\n            __atomic_store_n(&qcom_usb_debug_board_stage, 0u, __ATOMIC_RELEASE);\n            __atomic_store_n(&qcom_usb_debug_board_state, QCOM_USB_BOARD_REQUESTED, __ATOMIC_RELEASE);\n            goto out;\n        }\n        fail(QCOM_USB_DEBUG_INHERITED_STATE_REFUSED, 0);\n        goto out;\n    }\n"),
    # The board reset helper the serial verb calls.
    (
     'static int qcom_usb_control_halt_restart(unsigned int type);\n',
     
     'static int qcom_usb_control_halt_restart(unsigned int type);\n'
     'static int qcom_usb_sheng_fastboot(char *text, unsigned int capacity);\n'),
    # One poll pass, reporting why it did not run, and the control
    # channel only when the boot entry allows it.
    (
     'void qcom_usb_debug_poll(void)\n'
     '{\n'
     '    uint64_t flags;\n'
     '    uint8_t control_bytes[SXNU_CONTROL_WORK_BYTES];\n'
     '    struct qcom_usb_debug_status control_status = {0};\n'
     '    uint32_t generation = 0;\n'
     '    size_t control_bytes_count = 0;\n'
     '    int observed = 0;\n'
     '    if (native.status.phase != QCOM_USB_DEBUG_ACTIVE || !acquire(&flags)) return;\n'
     '    (void)poll_owned();\n'
     '    if (__atomic_load_n(&control_enabled, __ATOMIC_ACQUIRE) &&\n'
     '        native.status.phase == QCOM_USB_DEBUG_ACTIVE) {\n'
     '        buffer_status_owned();\n'
     '        bytes_copy(&control_status, &native.status, sizeof(control_status));\n'
     '        generation = dwc3_rx_generation(native.core);\n'
     '        control_bytes_count = dwc3_read(native.core, control_bytes,\n'
     '                                            sizeof(control_bytes));\n'
     '        observed = 1;\n'
     '    }\n'
     '    release(flags);\n'
     '    if (observed)\n'
     '        control_service(control_bytes, control_bytes_count, generation, &control_status);\n'
     '}\n',
     
     'int qcom_usb_debug_poll_ex(void)\n'
     '{\n'
     '    uint64_t flags;\n'
     '    uint8_t control_bytes[SXNU_CONTROL_WORK_BYTES];\n'
     '    struct qcom_usb_debug_status control_status = {0};\n'
     '    uint32_t generation = 0;\n'
     '    size_t control_bytes_count = 0;\n'
     '    int observed = 0, why;\n'
     '    if (native.status.phase != QCOM_USB_DEBUG_ACTIVE) return QCOM_USB_SNAPSHOT_BAD_ARGUMENT;\n'
     '    /* Start the control channel from the poll worker once the transport is\n'
     '     * active: this keeps the kernel patch free of a second startup path. */\n'
     '    if (!__atomic_load_n(&control_enabled, __ATOMIC_ACQUIRE) && sheng_control_allowed())\n'
     '        (void)qcom_usb_debug_control_start();\n'
     '    why = acquire_why(&flags);\n'
     '    if (why != QCOM_USB_SNAPSHOT_OK) return why;\n'
     '    (void)poll_owned();\n'
     '    if (__atomic_load_n(&control_enabled, __ATOMIC_ACQUIRE) &&\n'
     '        native.status.phase == QCOM_USB_DEBUG_ACTIVE) {\n'
     '        buffer_status_owned();\n'
     '        bytes_copy(&control_status, &native.status, sizeof(control_status));\n'
     '        generation = dwc3_rx_generation(native.core);\n'
     '        control_bytes_count = dwc3_read(native.core, control_bytes,\n'
     '                                            sizeof(control_bytes));\n'
     '        observed = 1;\n'
     '    }\n'
     '    release(flags);\n'
     '    if (observed)\n'
     '        control_service(control_bytes, control_bytes_count, generation, &control_status);\n'
     '    return QCOM_USB_SNAPSHOT_OK;\n'
     '}\n'
     'void qcom_usb_debug_poll(void)\n'
     '{\n'
     '    (void)qcom_usb_debug_poll_ex();\n'
     '}\n'),
    # The serial reboot verb, behind its own switch.
    (
     '    default:\n'
     '        return;\n'
     '    }\n'
     '    if (!reply_bytes) {\n',
     
     '    case SXNU_CONTROL_VERB_REBOOT_FASTBOOT:\n'
     '        /* No halt hook needed: the reset layer performs the restart itself. */\n'
     '        if (!sheng_control_reboot_allowed())\n'
     '            reply_bytes = control_reply_reboot(reply, sizeof reply, frame, "ERR", "disabled");\n'
     '        else if (__atomic_load_n(&control_reboot_requested, __ATOMIC_ACQUIRE) ||\n'
     '            __atomic_load_n(&control_reboot_taken, __ATOMIC_ACQUIRE))\n'
     '            reply_bytes = control_reply_reboot(reply, sizeof reply, frame, "ERR", "busy");\n'
     '        else {\n'
     '            reply_bytes = control_reply_reboot(reply, sizeof reply, frame, "OK", "queued");\n'
     '            reboot_accepted = 1;\n'
     '        }\n'
     '        break;\n'
     '    default:\n'
     '        return;\n'
     '    }\n'
     '    if (!reply_bytes) {\n'),
    # Remember which verb asked for the reset.
    (
     '        __atomic_store_n(&control_reboot_seq, frame->seq, __ATOMIC_RELAXED);\n'
     '        __atomic_store_n(&control_reboot_session, frame->session, __ATOMIC_RELAXED);\n'
     '        __atomic_store_n(&control_reboot_generation, generation, __ATOMIC_RELAXED);\n',
     
     '        __atomic_store_n(&control_reboot_seq, frame->seq, __ATOMIC_RELAXED);\n'
     '        __atomic_store_n(&control_reboot_session, frame->session, __ATOMIC_RELAXED);\n'
     '        __atomic_store_n(&control_reboot_generation, generation, __ATOMIC_RELAXED);\n'
     '        __atomic_store_n(&control_reboot_verb, (uint32_t)frame->verb, __ATOMIC_RELAXED);\n'),
    # Accept the board verb in the commit path.
    (
     '    if (accepted == SXNU_CONTROL_VERB_REBOOT && reboot_accepted) {\n',
     
     '    if ((accepted == SXNU_CONTROL_VERB_REBOOT ||\n'
     '         accepted == SXNU_CONTROL_VERB_REBOOT_FASTBOOT) && reboot_accepted) {\n'),
    # Drain the ACK, then let the board reset path run.
    (
     '        __atomic_store_n(&control_reboot_requested, 1u, __ATOMIC_RELEASE);\n'
     '    }\n'
     '}\n',
     
     '        __atomic_store_n(&control_reboot_requested, 1u, __ATOMIC_RELEASE);\n'
     '        if (accepted == SXNU_CONTROL_VERB_REBOOT_FASTBOOT) {\n'
     '            char text[192];\n'
     '            /* The ACK is at the tail of the transmit FIFO. Drain it inside a\n'
     '             * bounded window first, or the restart tears the link down before\n'
     '             * the host sees the reply. */\n'
     '            (void)qcom_usb_debug_wait_drained(2000u);\n'
     '            (void)qcom_usb_sheng_fastboot(text, (unsigned int)sizeof(text));\n'
     '            /* Reaching this line means the restart was refused. */\n'
     '            qcom_usb_debug_control_reboot_failed(-1);\n'
     '        }\n'
     '    }\n'
     '}\n'),
    # A refused restart answers the verb that asked.
    (
     '    frame.verb = SXNU_CONTROL_VERB_REBOOT;\n'
     '    frame.crc = 0;\n',
     
     '    frame.verb = __atomic_load_n(&control_reboot_verb, __ATOMIC_RELAXED);\n'
     '    frame.crc = 0;\n'),
    # One line, one ring append: the two console mirrors share one assembler,
    # and a refused append is retried a bounded number of times instead of
    # losing the byte. The MIRROR block explains the evidence.
    ('int qcom_usb_debug_wait_drained(unsigned int timeout_ms)\n{\n',
     MIRROR + 'int qcom_usb_debug_wait_drained(unsigned int timeout_ms)\n{\n'),
    ('    accepted = backlog_write(bytes, count);\n    if (native.status.phase != QCOM_USB_DEBUG_ACTIVE || !acquire(&flags)) return accepted;\n',
     '    accepted = mirror_append(bytes, count);\n    if (native.status.phase != QCOM_USB_DEBUG_ACTIVE || !acquire(&flags)) return accepted;\n'),
    # The poll a log write performs is not the worker loop: counting it
    # separately is what tells the two apart in a capture and on screen.
    ('    if (native.status.phase == QCOM_USB_DEBUG_ACTIVE) {\n        (void)poll_owned();\n',
     '    if (native.status.phase == QCOM_USB_DEBUG_ACTIVE) {\n        (void)poll_owned();\n        __atomic_fetch_add(&mirror_inline_polls, 1u, __ATOMIC_RELAXED);\n'),
    ('void qcom_usb_debug_putc(char c) { (void)qcom_usb_debug_write(&c, 1); }\n',
     PUTC),
    # Panic entry must not wait for a producer that may be this CPU.
    ('void qcom_usb_debug_panic_drain(void)\n{\n',
     'void qcom_usb_debug_panic_drain(void)\n{\n    mirror_panic_release();\n'),
    # The drain a reset waits on must see the last partial line, and the stop
    # the machine reaches must not leave bytes in the assembler.
    ('int qcom_usb_debug_wait_drained(unsigned int timeout_ms)\n{\n    uint64_t start, ticks;\n',
     'int qcom_usb_debug_wait_drained(unsigned int timeout_ms)\n{\n    mirror_flush();\n    uint64_t start, ticks;\n'),
    ('int qcom_usb_debug_stop(void)\n{\n',
     'int qcom_usb_debug_stop(void)\n{\n    mirror_flush();\n'),
    # The summary, worker plumbing and cold-start attempt.
    ('void qcom_usb_debug_get_status(struct qcom_usb_debug_status *status)',
     SUMMARY + 'void qcom_usb_debug_get_status(struct qcom_usb_debug_status *status)'),
]


# The wire header gains the one verb the sheng shim answers. Inserted before
# SCREENSHOT so the accept/commit range check (<= SHOTNEXT) still covers it.
HEADER_ADAPTATIONS = [
    (
     '    SXNU_CONTROL_VERB_REBOOT,\n'
     '    SXNU_CONTROL_VERB_SCREENSHOT,\n',
     
     '    SXNU_CONTROL_VERB_REBOOT,\n'
     '    SXNU_CONTROL_VERB_REBOOT_FASTBOOT,\n'
     '    SXNU_CONTROL_VERB_SCREENSHOT,\n'),
    (
     '    if (bytes == 10u && text[0] == \'S\' && text[1] == \'C\' && text[2] == \'R\' &&\n',
     
     '    if (bytes == 15u && text[0] == \'R\' && text[1] == \'E\' && text[2] == \'B\' &&\n'
     '        text[3] == \'O\' && text[4] == \'O\' && text[5] == \'T\' && text[6] == \'-\' &&\n'
     '        text[7] == \'F\' && text[8] == \'A\' && text[9] == \'S\' && text[10] == \'T\' &&\n'
     '        text[11] == \'B\' && text[12] == \'O\' && text[13] == \'O\' && text[14] == \'T\')\n'
     '        return SXNU_CONTROL_VERB_REBOOT_FASTBOOT;\n'
     '    if (bytes == 10u && text[0] == \'S\' && text[1] == \'C\' && text[2] == \'R\' &&\n'),
    (
     '    case SXNU_CONTROL_VERB_REBOOT: return "REBOOT";\n',
     
     '    case SXNU_CONTROL_VERB_REBOOT: return "REBOOT";\n'
     '    case SXNU_CONTROL_VERB_REBOOT_FASTBOOT: return "REBOOT-FASTBOOT";\n'),
]

# The transport's phase enum gains the two states the slot boot needs, and the
# staged header carries the worker interface for the kernel hook.
INCLUDE_ADAPTATIONS = [
    (
     'enum qcom_usb_debug_phase {\n'
     '    QCOM_USB_DEBUG_NOT_INITIALIZED,\n'
     '    QCOM_USB_DEBUG_DISABLED,\n'
     '    QCOM_USB_DEBUG_PREPARING,\n'
     '    QCOM_USB_DEBUG_ACTIVE,\n'
     '    QCOM_USB_DEBUG_STOPPED,\n'
     '    QCOM_USB_DEBUG_REFUSED,\n'
     '    QCOM_USB_DEBUG_IO_FAILED\n'
     '};\n',
     
     'enum qcom_usb_debug_phase {\n'
     '    QCOM_USB_DEBUG_NOT_INITIALIZED,\n'
     '    QCOM_USB_DEBUG_DISABLED,\n'
     '    QCOM_USB_DEBUG_INSPECTING,\n'
     '    QCOM_USB_DEBUG_WAIT_POWER,\n'
     '    QCOM_USB_DEBUG_PREPARING,\n'
     '    QCOM_USB_DEBUG_ACTIVE,\n'
     '    QCOM_USB_DEBUG_REFUSED,\n'
     '    QCOM_USB_DEBUG_IO_FAILED,\n'
     '    QCOM_USB_DEBUG_STOPPED\n'
     '};\n'),
]

# sheng: worker, heartbeat and cold-start plumbing shared by the staged transport
# and the kernel hook in bsd/kern/bsd_init.c. Appended to the staged
# include/QcomXnuUsbDebug.h, so the pinned module keeps its exact contents.
WORKER_DIAG = """
#ifndef QCOM_USB_WORKER_DIAG_H
#define QCOM_USB_WORKER_DIAG_H
/* Result of qcom_usb_debug_status_snapshot() and qcom_usb_debug_poll_ex(). */
enum qcom_usb_snapshot_result {
    QCOM_USB_SNAPSHOT_OK = 0,
    QCOM_USB_SNAPSHOT_WRONG_CPU = 1,
    QCOM_USB_SNAPSHOT_BUSY = 2,
    QCOM_USB_SNAPSHOT_BAD_ARGUMENT = 3
};

enum qcom_usb_worker_state {
    QCOM_USB_WORKER_UNSTARTED = 0,
    QCOM_USB_WORKER_CREATING = 1,
    QCOM_USB_WORKER_RUNNING = 2,
    QCOM_USB_WORKER_UNAVAILABLE = 3,
    QCOM_USB_WORKER_STOPPED = 4
};

/* The kernel worker publishes one of these after every tick. The boot screen
 * reads it through qcom_usb_debug_describe(), so the screen never has to run on
 * the boot CPU and never polls the transport itself. */
typedef struct qcom_usb_worker_report {
    uint32_t state;
    uint32_t start_result;
    uint32_t cpu_before_bind;
    uint32_t cpu_after_bind;
    uint32_t boot_cpu;
    uint32_t bound;
    uint32_t phase_seen;
    uint32_t last_error;
    uint64_t ticks;
    uint64_t poll_ok;
    uint64_t poll_busy;
    uint64_t wrong_cpu;
    uint64_t status_valid;
    uint64_t last_tick_ms;
    uint64_t max_gap_ms;
    uint64_t resume_calls;
    int32_t resume_rc;
    uint32_t offers;
    uint32_t board_state;
} qcom_usb_worker_report;

void qcom_usb_debug_worker_publish(const qcom_usb_worker_report *report);
int qcom_usb_debug_worker_snapshot(qcom_usb_worker_report *report);
/* Fills *status only from a real snapshot: 0 filled, 1 the caller is not on the
 * boot CPU, 2 another context holds the transport, 3 a null argument. */
int qcom_usb_debug_status_snapshot(qcom_usb_debug_status *status);
/* One poll pass, reporting why it did not run. 0 serviced, 1 wrong CPU,
 * 2 busy, 3 the transport is not ACTIVE. qcom_usb_debug_poll() keeps the
 * pinned signature for the other callers. */
int qcom_usb_debug_poll_ex(void);
/* Worker only: one rate-limited [hb] line from the transport's own counters. */
void qcom_usb_debug_heartbeat(uint64_t worker_tick, unsigned int cpu);
/* Boot progress marker for the resume and exec paths: one relaxed store, so it
 * is safe inside the scheduler lock. The heartbeat carries the value. */
void qcom_usb_debug_note_step(unsigned int step);
/* Scheduler path only: store one pid 1 block record. Never prints, never
 * allocates and never takes a lock, because the caller holds the scheduler. */
void qcom_usb_debug_note_pid1_block(const uint64_t *bt, unsigned int depth,
    uint64_t event, unsigned int reason);
/* Worker only: print the pid 1 block records the scheduler path stored, and one
 * QUIET line when that set stops growing. */
void qcom_usb_debug_p1_drain(void);
/* The resume path inside the scheduler lock, one store per point. The value
 * travels in the heartbeat, so a machine that stops in there says where. */
enum qcom_usb_boot_step {
    QCOM_USB_STEP_NONE = 0,
    QCOM_USB_STEP_RESUME_ENTER = 1,
    QCOM_USB_STEP_RESUME_THREADQ = 2,
    QCOM_USB_STEP_RESUME_SPLSCHED = 3,
    QCOM_USB_STEP_RESUME_LOCK = 4,
    QCOM_USB_STEP_RESUME_COUNT = 5,
    QCOM_USB_STEP_RESUME_UPDATE = 6,
    QCOM_USB_STEP_RESUME_UPDATED = 7
};
/* Opt-in device-only power attempt for a slot boot whose USB power domain the
 * firmware left collapsed. Returns 1 when the core reads back as a powered
 * DEVICE controller; never forces the role and never skips the halt check. */
int qcom_usb_debug_cold_prepare(void);


#endif"""


def fail(message):
    raise SystemExit('sheng-usb-debug: ' + message)


def compile_flags(record):
    """The record's flags without the source, dependency and output operands."""
    args = record['arguments']
    cwd = Path(record['directory']).resolve()
    source = Path(record['file'])
    source = (source if source.is_absolute() else cwd / source).resolve()
    consumes = {'-o', '-MF', '-MT', '-MQ', '-MJ', '-dependency-file',
                '--serialize-diagnostics', '-serialize-diagnostics'}
    discard = {'-c', '-fsyntax-only', '-M', '-MM', '-MD', '-MMD', '-MP', '-MG',
               '-save-temps', '-save-temps=obj'}
    flags = [args[0]]
    index = 1
    while index < len(args):
        arg = args[index]
        if arg in consumes:
            if index + 1 >= len(args):
                fail('truncated output option in the compile record')
            index += 2
            continue
        if arg in discard or arg == record['file'] or arg == str(source):
            index += 1
            continue
        if not arg.startswith('-') and (cwd / arg).resolve() == source:
            index += 1
            continue
        if any(arg.startswith(prefix) and len(arg) > len(prefix) for prefix in ('-o', '-MF', '-MT', '-MQ', '-MJ')):
            index += 1
            continue
        flags.append(arg)
        index += 1
    if not any('arm64' in flag or 'aarch64' in flag for flag in flags):
        fail('the compile record is not an ARM64 XNU record')
    return flags, cwd


def llvm_tool(name, fallback):
    """Homebrew LLVM first (the driver puts it on PATH), then the Xcode tool."""
    found = shutil.which(name)
    if found:
        return [found]
    bundled = Path('/opt/homebrew/opt/llvm/bin') / name
    return [str(bundled)] if bundled.is_file() else fallback


def symbols(nm, mode, archive):
    text = subprocess.run([*nm, mode, '--extern-only', str(archive)],
                          capture_output=True, text=True, check=True).stdout
    return {line.split()[-1] for line in text.splitlines() if line.strip() and not line.endswith(':')}



PANEL_LINES = [
    'int qcom_usb_debug_describe(char *out, unsigned int capacity)',
    '{',
    '    char *p = out;',
    '    unsigned int i, enabled = 0, gated = 0;',
    '    int inherited = __atomic_load_n(&native.inherited_valid, __ATOMIC_ACQUIRE) ? 1 : 0;',
    '    int snapshot = __atomic_load_n(&native.snapshot_valid, __ATOMIC_ACQUIRE) ? 1 : 0;',
    '    qcom_usb_worker_report worker;',
    '    if (!out || capacity < 1024u) return 0;',
    '    (void)qcom_usb_debug_worker_snapshot(&worker);',
    '    /* The panel is ten rows of about forty-four columns and drops what does',
    '     * not fit, which used to cut off exactly the register data that explains a',
    '     * failure. The hand-off therefore comes first: what the board answered,',
    '     * which core resumed and what that core got, then the branch clock that',
    '     * did not come up with the value written and read back. */',
    '    p = sheng_unsigned(p, "bd=", __atomic_load_n(&qcom_usb_debug_board_state, __ATOMIC_RELAXED));',
    '    p = sheng_signed(p, " stg=", (int)__atomic_load_n(&qcom_usb_debug_board_stage, __ATOMIC_RELAXED));',
    '    p = sheng_signed(p, " rc=", (int)__atomic_load_n(&qcom_usb_debug_resume_rc, __ATOMIC_RELAXED));',
    '    p = sheng_unsigned(p, " c=", __atomic_load_n(&qcom_usb_debug_resume_cpu, __ATOMIC_RELAXED));',
    "    *p++ = '/';",
    '    p = sheng_number(p, worker.boot_cpu);',
    '    p = sheng_unsigned(p, " n=", __atomic_load_n(&qcom_usb_debug_resume_checks, __ATOMIC_RELAXED));',
    '    p = sheng_text(p, " q=");',
    '    p = sheng_number(p, __atomic_load_n(&qcom_usb_debug_qcc_before, __ATOMIC_RELAXED));',
    "    *p++ = '>';",
    '    p = sheng_number(p, native.status.qcom_result);',
    "    *p++ = '\\n';",
    '    p = sheng_text(p, "cb ");',
    '    p = sheng_number(p, __atomic_load_n(&qcom_usb_debug_cold_cbcr_index, __ATOMIC_RELAXED));',
    '    p = sheng_hex32(p, " @", __atomic_load_n(&qcom_usb_debug_cold_cbcr_offset, __ATOMIC_RELAXED));',
    '    p = sheng_hex32(p, " ", __atomic_load_n(&qcom_usb_debug_cold_cbcr_before, __ATOMIC_RELAXED));',
    '    p = sheng_hex32(p, ">", __atomic_load_n(&qcom_usb_debug_cold_cbcr_after, __ATOMIC_RELAXED));',
    '    p = sheng_unsigned(p, " w", __atomic_load_n(&qcom_usb_debug_cold_cbcr_waits, __ATOMIC_RELAXED));',
    "    *p++ = '\\n';",
    '    {',
    '        static const QUSB_U32 live_cbcr[5] = QUD_GCC_CBCR_OFFSETS;',
    '        QUSB_U32 live_gdscr = 0, live_cfg = 0, live_bcr = 0, live_en = 0, live_off = 0;',
    '        int live = sheng_live32(QUD_GCC_GDSCR_OFFSET, &live_gdscr) &&',
    '                   sheng_live32(QUD_GCC_CFG_GDSCR_OFFSET, &live_cfg) &&',
    '                   sheng_live32(QUD_GCC_BCR_OFFSET, &live_bcr);',
    '        for (i = 0; i < 5u && live; i++) {',
    '            QUSB_U32 v = 0;',
    '            if (!sheng_live32(live_cbcr[i], &v)) { live = 0; break; }',
    '            if (v & 1u) live_en |= 1u << i;',
    '            if (v & 0x80000000u) live_off |= 1u << i;',
    '        }',
    '        p = sheng_known_number(p, "live up=", live, (live_cfg >> 16) & 1u);',
    '        p = sheng_known_number(p, " rst=", live, live_bcr & 1u);',
    '        p = sheng_known_hex32(p, " en=", live, live_en);',
    '        p = sheng_known_hex32(p, " off=", live, live_off);',
    '        p = sheng_signed(p, " dwc3=", (int)__atomic_load_n(&native_usb_stats[0], __ATOMIC_RELAXED));',
    '    }',
    "    *p++ = '\\n';",
    '    p = sheng_text(p, "st=");',
    '    p = sheng_number(p, native.status.phase);',
    "    *p++ = ' ';",
    '    p = sheng_text(p, sheng_phase_name(native.status.phase));',
    '    p = sheng_unsigned(p, " err=", native.status.error);',
    '    p = sheng_unsigned(p, " iof=", native.status.io_failed);',
    '    p = sheng_unsigned(p, " step=", __atomic_load_n(&native.boot_step, __ATOMIC_RELAXED));',
    "    *p++ = '\\n';",
    '    p = sheng_unsigned(p, "wk st=", worker.state);',
    '    p = sheng_unsigned(p, " cpu=", worker.cpu_before_bind);',
    "    *p++ = '/';",
    '    p = sheng_number(p, worker.cpu_after_bind);',
    '    p = sheng_unsigned(p, " tick=", worker.ticks);',
    '    p = sheng_unsigned(p, " busy=", worker.poll_busy);',
    '    p = sheng_unsigned(p, " poll=", native.status.poll_calls);',
    "    *p++ = '\\n';",
    '    p = sheng_unsigned(p, "ok=", worker.poll_ok);',
    '    p = sheng_unsigned(p, " wc=", worker.wrong_cpu);',
    '    p = sheng_unsigned(p, " gap=", worker.max_gap_ms);',
    '    for (i = 0; i < 5u; i++) {',
    '        if (native.inherited.gcc_cbcr[i] & 1u) enabled |= 1u << i;',
    '        /* CLK_OFF is bit 31, the enable bit is bit 0: a voted clock can run',
    '         * with this CPU\'s enable bit clear, so both are reported apart. */',
    '        if (native.inherited.gcc_cbcr[i] & 0x80000000u) gated |= 1u << i;',
    '    }',
    '    p = sheng_known_hex32(p, " enum=", inherited, enabled);',
    '    p = sheng_known_hex32(p, " eoff=", inherited, gated);',
    "    *p++ = '\\n';",
    '    p = sheng_known_number(p, "usb dtr=", snapshot, native.snapshot.dtr);',
    '    p = sheng_known_number(p, " cfg=", snapshot, native.snapshot.configured);',
    '    p = sheng_known_number(p, " ep=", snapshot, native.snapshot.enabled_endpoints);',
    '    p = sheng_unsigned(p, " phy=", native.status.phy_owned);',
    '    p = sheng_unsigned(p, " vbus=", native.status.vbus_owned);',
    "    *p++ = '\\n';",
    '    p = sheng_unsigned(p, "log pnd=", soc_usb_buffer_pending(&usb_log_buffer));',
    '    p = sheng_unsigned(p, " ovf=", soc_usb_buffer_dropped(&usb_log_buffer) +',
    '                                    (native.core_initialized ? dwc3_dropped(native.core) : 0));',
    '    p = sheng_unsigned(p, " ctn=", __atomic_load_n(&usb_log_buffer.contended, __ATOMIC_RELAXED));',
    '    p = sheng_unsigned(p, " mll=", __atomic_load_n(&mirror_lost, __ATOMIC_RELAXED));',
    "    *p++ = '\\n';",
    '    p = sheng_unsigned(p, "smmu dom=", native.status.domain_result);',
    '    p = sheng_unsigned(p, " slot=", native.status.domain_slot);',
    '    p = sheng_unsigned(p, " asid=", native.status.domain_asid);',
    '    p = sheng_unsigned(p, " lease=", native.status.dma_lease_active);',
    "    *p++ = '\\n';",
    '    *p = 0;',
    '    return (int)(p - out);',
    '}',
]


CONT_TAIL = r"""
    /* The core is started. Release the early critical section before waiting for
     * the host: that wait can last seconds and must not keep this CPU's
     * interrupts masked. 2 tells the caller the transport is mid-start. */
    native.status.phase = QCOM_USB_DEBUG_PREPARING;
    buffer_status_owned();
    release(flags);
    return 2;
out:
    buffer_status_owned();
    release(flags);
    return 0;
}
"""

BOARD = r"""
/* Board power hand-off. init() cannot power the block: the rails are off, the
 * GDSC is collapsed and the branch clocks only come up from a thread that can
 * sleep. It publishes one request; the board thread runs the only authorized
 * sequence and publishes READY or FAILED with its stage. The bound transport
 * thread consumes that answer and resumes, because resume() takes the same lock
 * init takes and only the boot CPU may own it. */
volatile unsigned int qcom_usb_debug_board_state;
volatile unsigned int qcom_usb_debug_board_stage;
volatile unsigned int qcom_usb_debug_board_cpu;
volatile unsigned int qcom_usb_debug_resume_cpu;
volatile unsigned int qcom_usb_debug_resume_rc;
volatile unsigned int qcom_usb_debug_resume_checks;
volatile unsigned int qcom_usb_debug_qcc_before;

unsigned int qcom_usb_debug_board_request(void)
{
    return __atomic_load_n(&qcom_usb_debug_board_state, __ATOMIC_ACQUIRE);
}

void qcom_usb_debug_board_publish(unsigned int state, unsigned int stage)
{
    __atomic_store_n(&qcom_usb_debug_board_stage, stage, __ATOMIC_RELAXED);
    __atomic_store_n(&qcom_usb_debug_board_cpu, (unsigned int)cpu_number(), __ATOMIC_RELAXED);
    /* The state last: a reader that sees READY must also see the stage. */
    __atomic_store_n(&qcom_usb_debug_board_state, state, __ATOMIC_RELEASE);
}
"""

AWAIT = r"""
/* The enumeration wait, outside the early critical section: each slice takes the
 * lock, services one poll and gives it back before sleeping. The host may open
 * the port seconds after the core starts, and that wait used to run with this
 * CPU's interrupts masked. The budget still bounds the start; the resident
 * worker keeps polling afterwards, and the panel reports configured and DTR. */
static int qcom_usb_debug_await_enumeration(void)
{
    uint64_t flags, start = counter();
    const uint64_t budget = native.status.counter_frequency * 5u;
    unsigned int spins = 0;
    int events = 0, ready = 0;

    usb_diag_polling = 1;
    for (;;) {
        if (!acquire(&flags)) {
            if (++spins > 20000u) { usb_diag_polling = 0; return 0; }
            delay_us(0, 1000);
            continue;
        }
        backlog_drain_owned();
        events = dwc3_poll(native.core, 64);
        native.status.poll_calls++;
        native.status.last_poll_events = events < 0 ? 0u : (uint32_t)events;
        if (native.status.poll_calls == 1u) diag_checkpoint(QCOM_USB_DEBUG_DIAG_FIRST_POLL);
        ready = dwc3_ready(native.core);
        if (events < 0 || native.status.io_failed) {
            usb_diag_polling = 0;
            fail(QCOM_USB_DEBUG_CORE_POLL_FAILED, events);
            (void)restore_after_failure();
            buffer_status_owned();
            release(flags);
            return 0;
        }
        buffer_status_owned();
        release(flags);
        if (ready) break;
        if (counter() - start >= budget) break;
        delay_us(0, 1000);
    }
    if (!acquire(&flags)) return 0;
    usb_diag_polling = 0;
    if (usb_diag_mode >= 201u && usb_diag_mode <= 203u) diag_reset(12);
    dwc3_snapshot(native.core, &native.snapshot);
    __atomic_store_n(&native.snapshot_valid, 1u, __ATOMIC_RELEASE);
    diag_checkpoint(QCOM_USB_DEBUG_DIAG_ENUM_DONE);
    native.status.phase = QCOM_USB_DEBUG_ACTIVE;
    buffer_status_owned();
    release(flags);
    return 1;
}
"""

RESUME = r"""
/* Resume a transport the early pass parked. The board thread published READY, so
 * the power tree is up; this re-runs the qualification against the live
 * registers and then continues on the state init left behind. Returns
 * QCOM_USB_RESUME_*, so the caller tells a wrong core from a held lock from a
 * hardware refusal instead of seeing one boolean 0. */
int qcom_usb_debug_resume(void)
{
    uint64_t flags = 0;
    QUSB_RESULT result;
    QUSB_INHERITED inherited;
    int why, ret = 0, rc;

    __atomic_store_n(&qcom_usb_debug_resume_cpu, (unsigned int)cpu_number(), __ATOMIC_RELAXED);
    why = acquire_why(&flags);
    if (why == QCOM_USB_SNAPSHOT_WRONG_CPU) { rc = QCOM_USB_RESUME_WRONG_CPU; goto done; }
    if (why == QCOM_USB_SNAPSHOT_BUSY) { rc = QCOM_USB_RESUME_BUSY; goto done; }
    if (why != QCOM_USB_SNAPSHOT_OK) { rc = QCOM_USB_RESUME_NONE; goto done; }
    if (native.status.phase == QCOM_USB_DEBUG_ACTIVE) {
        rc = QCOM_USB_RESUME_ACTIVE; release(flags); goto done;
    }
    /* Only a transport the early pass parked can resume, and only with the
     * mappings that pass made: the early entry point is never re-entered. */
    if (native.status.phase != QCOM_USB_DEBUG_WAIT_POWER ||
        !native.gcc_va || !native.usb_va || !native.smmu_va) {
        rc = QCOM_USB_RESUME_NONE; release(flags); goto done;
    }
    /* The board thread, not this one, owns the power tree: without its answer
     * there is nothing to re-check. */
    if (qcom_usb_debug_board_request() != QCOM_USB_BOARD_READY) {
        rc = QCOM_USB_RESUME_NOT_READY; release(flags); goto done;
    }
    __atomic_store_n(&qcom_usb_debug_qcc_before, native.status.qcom_result, __ATOMIC_RELAXED);
    __atomic_fetch_add(&qcom_usb_debug_resume_checks, 1u, __ATOMIC_RELAXED);
    result = QcomUsbInspectInherited(physical_read, 0, &inherited);
    native.status.qcom_result = (uint32_t)result;
    native.inherited = inherited;
    __atomic_store_n(&native.inherited_valid, 1u, __ATOMIC_RELEASE);
    if (result != QusbQualified) {
        /* Still refused: keep qcc, stay parked, write no register. */
        native.status.error = QCOM_USB_DEBUG_INHERITED_STATE_REFUSED;
        rc = QCOM_USB_RESUME_REFUSED; release(flags); goto done;
    }
    native.status.error = QCOM_USB_DEBUG_OK;
    native.status.phase = QCOM_USB_DEBUG_PREPARING;
    /* continue_locked takes over from here and releases the lock itself. */
    ret = qcom_usb_debug_continue_locked(flags, &inherited);
    if (ret == 2) ret = qcom_usb_debug_await_enumeration();
    rc = ret ? QCOM_USB_RESUME_ACTIVE : QCOM_USB_RESUME_FAILED;
done:
    __atomic_store_n(&qcom_usb_debug_resume_rc, (unsigned int)rc, __ATOMIC_RELAXED);
    return rc;
}
"""

def sheng_panel(text):
    head = 'int qcom_usb_debug_describe(char *out, unsigned int capacity)'
    if text.count(head) != 1:
        fail('describe: matched %d times' % text.count(head))
    start = text.index(head)
    end = text.index(chr(10) + '}' + chr(10), start) + 3
    return text[:start] + chr(10).join(PANEL_LINES) + chr(10) + text[end:]


def sheng_restructure(text):
    decls_old = (chr(10).join([
        '    QUSB_DOMAIN_RESULT domain_result;',
        '    QUSB_INHERITED inherited;',
        '    struct dwc3_platform platform;',
        '    static const struct dwc3_identity identity = {',
        '        QUD_USB_VID, QUD_USB_PID, "UniXNU", QUD_USB_PRODUCT, QUD_USB_SERIAL',
        '    };',
    ]) + chr(10))
    if text.count(decls_old) != 1:
        fail('init declarations: matched %d times' % text.count(decls_old))
    text = text.replace(decls_old, '    QUSB_INHERITED inherited;' + chr(10))

    gate = '    diag_checkpoint(QCOM_USB_DEBUG_DIAG_GATES_WIDTH);' + chr(10)
    if text.count(gate) != 1:
        fail('gates checkpoint: matched %d times' % text.count(gate))
    idx = text.index(gate)

    end = chr(10).join([
        '    if (usb_diag_enabled && native.status.phase == QCOM_USB_DEBUG_REFUSED)',
        '        diag_reset(12u + 4u * native.status.error);',
        '    return ret;',
        '}',
        '',
    ])
    if text.count(end) != 1:
        fail('init epilogue: matched %d times' % text.count(end))
    k = text.index(end, idx)
    body = text[idx:k + len(end) - 2]
    loop = '    usb_diag_polling = 1;' + chr(10)
    if body.count(loop) != 1:
        fail('enumeration loop: matched %d times' % body.count(loop))
    body = body[:body.index(loop)]

    init_tail = chr(10).join([
        '    /* Qualified. The power tree is up and the mappings exist, so the',
        '     * sequence runs here for an inherited fastboot state and from',
        '     * qcom_usb_debug_resume() after the board thread brought a collapsed',
        '     * block up. */',
        '    /* continue_locked releases the lock itself and returns 2 when the',
        '     * core is started and the enumeration wait still has to run. */',
        '    ret = qcom_usb_debug_continue_locked(flags, &inherited);',
        '    if (ret == 2) ret = qcom_usb_debug_await_enumeration();',
        '    return ret;',
        'out:',
        '    buffer_status_owned();',
        '    release(flags);',
        '    if (usb_diag_enabled && native.status.phase == QCOM_USB_DEBUG_REFUSED)',
        '        diag_reset(12u + 4u * native.status.error);',
        '    return ret;',
        '}',
        '',
    ])
    cont_head = chr(10).join([
        '/* The half of init() that only runs against a block that qualified. The lock',
        ' * is held on entry and released here, before the enumeration wait: nothing is',
        ' * re-entered, no mapping is made twice, and every DEVICE, halt, SMMU and DMA',
        ' * check stays on the path. Returns 0 on failure and 2 when the core is',
        ' * started and the enumeration wait still has to run. */',
        'static int qcom_usb_debug_continue_locked(uint64_t flags, const QUSB_INHERITED *inherited_ptr)',
        '{',
        '    QUSB_INHERITED inherited = *inherited_ptr;',
        '    const uint64_t frequency = native.status.counter_frequency;',
        '    int ret = 0;',
        '    QUSB_DOMAIN_RESULT domain_result;',
        '    struct dwc3_platform platform;',
        '    static const struct dwc3_identity identity = {',
        '        QUD_USB_VID, QUD_USB_PID, "UniXNU", QUD_USB_PRODUCT, QUD_USB_SERIAL',
        '    };',
        '',
    ])
    text = (text[:idx] + init_tail + cont_head + body + CONT_TAIL +
            AWAIT + RESUME + text[k + len(end):])

    proto = (BOARD.lstrip(chr(10)) +
             'static int qcom_usb_debug_continue_locked(uint64_t flags, const QUSB_INHERITED *inherited_ptr);' + chr(10) +
             'static int qcom_usb_debug_await_enumeration(void);') + chr(10)
    marker = 'int qcom_usb_debug_init(void)' + chr(10)
    if text.count(marker) != 1:
        fail('init definition: matched %d times' % text.count(marker))
    text = text.replace(marker, proto + marker)
    return sheng_panel(text)

def main():
    if os.environ.get('XNU_NATIVE_USB_DEBUG') != '1':
        print('sheng-usb-debug: CONFIG_XNU_NATIVE_USB_DEBUG is off, nothing to build')
        return
    if not (ROOT / '.cache/xnu-work').is_dir():
        fail(f'not the assembly tree: {ROOT} (run this from the tree the assembler writes)')
    if not MODULE.is_dir():
        fail(f'module missing: {MODULE} (git submodule update --init drivers/QcomXnuUsbDebug)')
    head = subprocess.run(['git', '-C', str(MODULE), 'rev-parse', 'HEAD'],
                          capture_output=True, text=True, check=True).stdout.strip()
    dirty = subprocess.run(['git', '-C', str(MODULE), 'status', '--porcelain'],
                           capture_output=True, text=True, check=True).stdout.strip()
    if dirty:
        fail('the pinned module has local changes; keep sheng adaptations in package/usb-debug')
    if head != PINNED:
        fail(f'QcomXnuUsbDebug is {head}, the sheng port is qualified against {PINNED}')
    if not RECORD.is_file():
        fail(f'compile record missing: {RECORD} (run the first kernel pass)')
    record = json.loads(RECORD.read_text().strip().rstrip(','))
    flags, cwd = compile_flags(record)

    OUT.mkdir(parents=True, exist_ok=True)
    if SRC.exists():
        shutil.rmtree(SRC)
    for name in ('include', 'kernel', 'soc', 'usb'):
        shutil.copytree(MODULE / name, SRC / name)
    shutil.copyfile(DEVICE / 'package/usb-debug/ShengSm8550.h', SRC / 'soc/ShengSm8550.h')
    # The sheng entry points live next to the module's own, so the six XNU hook
    # units and any C caller see one header.
    include = SRC / 'include/QcomXnuUsbDebug.h'
    include_text = include.read_text()
    for old, new in INCLUDE_ADAPTATIONS:
        if include_text.count(old) != 1:
            fail(f'header adaptation matched {include_text.count(old)} times: {old.splitlines()[0]!r}')
        include_text = include_text.replace(old, new)
    include.write_text(include_text)
    with include.open('a') as header:
        header.write(WORKER_DIAG + """
/* sheng board additions, defined in kernel/QcomXnuUsbDebug.c. */
int qcom_usb_debug_claimed(void);
int qcom_usb_debug_owns_usb(void);
int qcom_usb_debug_describe(char *out, unsigned int capacity);
int qcom_usb_debug_screen_state(void);
/* Which power-domain completion signal the cold attempt saw: 1 CFG_GDSCR
 * bit16, 2 GDSCR bit31, 3 both, 0 neither. */
extern volatile unsigned int qcom_usb_debug_cold_wait;
/* Board power hand-off. The early pass cannot power the block: the rails are
 * off, the GDSC is collapsed and the branch clocks only come up from a thread
 * that can sleep. It publishes one request and exactly one board sequence
 * answers it with READY or FAILED and its stage. A state value and not a flag,
 * so a reader that arrives after the answer still consumes it. */
enum qcom_usb_board_state {
    QCOM_USB_BOARD_IDLE = 0,
    QCOM_USB_BOARD_REQUESTED = 1,
    QCOM_USB_BOARD_READY = 2,
    QCOM_USB_BOARD_FAILED = 3
};
extern volatile unsigned int qcom_usb_debug_board_state;
extern volatile unsigned int qcom_usb_debug_board_stage;
extern volatile unsigned int qcom_usb_debug_board_cpu;
extern volatile unsigned int qcom_usb_debug_resume_cpu;
extern volatile unsigned int qcom_usb_debug_resume_rc;
extern volatile unsigned int qcom_usb_debug_resume_checks;
extern volatile unsigned int qcom_usb_debug_qcc_before;
unsigned int qcom_usb_debug_board_request(void);
void qcom_usb_debug_board_publish(unsigned int state, unsigned int stage);
/* Resume results, never collapsed into a bool: the caller has to tell a wrong
 * core from a held lock from a hardware refusal. */
#define QCOM_USB_RESUME_ACTIVE 1
#define QCOM_USB_RESUME_NONE 0
#define QCOM_USB_RESUME_WRONG_CPU (-1)
#define QCOM_USB_RESUME_BUSY (-2)
#define QCOM_USB_RESUME_NOT_READY (-3)
#define QCOM_USB_RESUME_REFUSED (-4)
#define QCOM_USB_RESUME_FAILED (-5)
int qcom_usb_debug_resume(void);
""")

    source = SRC / 'kernel/QcomXnuUsbDebug.c'
    text = source.read_text()
    for old, new in ADAPTATIONS:
        if text.count(old) != 1:
            fail(f'adaptation anchor matched {text.count(old)} times: {old.splitlines()[0]!r}')
        text = text.replace(old, new)
    text = sheng_restructure(text)
    source.write_text(text)

    header = SRC / 'kernel/QcomUsbControl.h'
    text = header.read_text()
    for old, new in HEADER_ADAPTATIONS:
        if text.count(old) != 1:
            fail(f'header anchor matched {text.count(old)} times: {old.splitlines()[0]!r}')
        text = text.replace(old, new)
    header.write_text(text)

    clang = flags[0]
    objects = []
    report = {'hardware_verified': False, 'kernel_linked': False, 'module_commit': head,
              'compile_record_sha256': hashlib.sha256(RECORD.read_bytes()).hexdigest(),
              'source_sha256': {}, 'commands': []}
    # XNU's own warning set is tuned for Apple sources; keep the module's two
    # extra compatibility switches and stay non-fatal so the log shows warnings.
    defines = ['-I' + str(SRC), '-I' + str(SRC / 'kernel'), '-I' + str(SRC / 'include'),
               '-DQUD_SOC_HEADER="soc/ShengSm8550.h"',
               '-Wno-reserved-identifier', '-Wno-pre-c11-compat', '-Wno-switch-default']
    for unit in UNITS:
        obj = OUT / (Path(unit).stem + '.o')
        command = flags + defines + ['-c', str(SRC / unit), '-o', str(obj)]
        report['commands'].append(command)
        with (OUT / (obj.stem + '.log')).open('w') as log:
            result = subprocess.run(command, cwd=cwd, stdout=log, stderr=subprocess.STDOUT, check=False)
        if result.returncode:
            print((OUT / (obj.stem + '.log')).read_text()[-4000:], file=sys.stderr)
            fail(f'{unit} did not compile')
        objects.append(str(obj))
    for path in sorted(SRC.rglob('*')):
        if path.is_file():
            report['source_sha256'][str(path.relative_to(SRC))] = hashlib.sha256(path.read_bytes()).hexdigest()

    archive = OUT / 'libQcomXnuUsbDebug.a'
    archive.unlink(missing_ok=True)
    subprocess.run([*llvm_tool('llvm-ar', ['xcrun', 'ar']), 'rcs', str(archive), *objects], check=True)
    nm = llvm_tool('llvm-nm', ['xcrun', 'nm'])
    defined = symbols(nm, '--defined-only', archive)
    imported = symbols(nm, '--undefined-only', archive) - defined
    unexpected = imported - ALLOWED_IMPORTS
    if unexpected:
        fail('unexpected kernel imports: ' + ', '.join(sorted(unexpected)))
    missing = set(PUBLIC_EXPORTS.values()) - defined
    if missing:
        fail('missing exports: ' + ', '.join(sorted(missing)))
    # The identity-DMA path exists only in soc/QcomUsbQualify.c; the native
    # backend must import the private translated domain instead.
    native_imports = symbols(nm, '--undefined-only', OUT / 'QcomXnuUsbDebug.o')
    if any(name in native_imports for name in ('_QcomUsbEnterIdentityDma', '_QcomUsbRestoreDma')):
        fail('the identity-DMA fallback must not be used by the sheng transport')
    report['external_imports'] = sorted(imported)
    report['public_exports'] = sorted(PUBLIC_EXPORTS.values())
    report['archive_sha256'] = hashlib.sha256(archive.read_bytes()).hexdigest()
    report['warnings'] = {Path(obj).stem: sum(1 for line in (OUT / (Path(obj).stem + '.log')).read_text().splitlines()
                                          if 'warning:' in line) for obj in objects}
    (OUT / 'build-report.json').write_text(json.dumps(report, indent=2) + '\n')
    digest = report['archive_sha256']
    print(f'PASS: sheng USB CDC transport {head[:12]} -> {archive} sha256 {digest}')
    print('imports: ' + ' '.join(report['external_imports']))
    print('warnings: ' + ' '.join(f'{k}={v}' for k, v in sorted(report['warnings'].items())))


if __name__ == '__main__':
    main()
