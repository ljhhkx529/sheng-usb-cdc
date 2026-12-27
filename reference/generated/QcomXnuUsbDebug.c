/* SPDX-License-Identifier: MIT
 * Native XNU backend for the freestanding DWC3 core. No EFI state,
 * Android, pstore, partition, filesystem, allocation or scheduler dependency.
 */
#include "QcomXnuUsbDebug.h"
#include "QcomUsbBuffer.h"
#include "QcomUsbControl.h"
#include "QcomUsbScreenshot.h"
#include "../usb/Dwc3.h"
#include "../soc/QcomUsbQualify.h"
#include "../soc/QcomUsbDmaDomain.h"
#include <machine/machine_routines.h>
#include <kern/cpu_number.h>
#include <pexpert/pexpert.h>

#define NATIVE_CONTEXT_BYTES DWC3_CONTEXT_BYTES
#define GCC_BYTES QUD_GCC_BYTES
#define USB_BYTES QUD_DWC3_BYTES
#define PAGE_BYTES 4096u
#define USB_GCTL 0xc110u
#define USB_DCTL 0xc704u
#define USB_DSTS 0xc70cu
#define USB_GHWPARAMS0 0xc140u
#define USB_GUSB2PHYCFG 0xc200u
#define USB_PHY_KEEP_AWAKE_MASK ((1u << 6) | (1u << 8))
#define USB_RUN_STOP (1u << 31)
#define USB_HALTED (1u << 22)
#define USB_HS_PHY_CTRL QUD_QSCRATCH_HS_PHY_CTRL_OFFSET
#define USB_SW_VBUS_MASK QUD_QSCRATCH_VBUS_MASK
#define COUNTER_MAX_FREQUENCY UINT64_C(1000000000)
#define CONTROL_PE_RESTART_CPU 1u
/* sheng: the control channel is off unless the boot entry asks for it, and the
 * reset verb needs a second, separate switch. A console whose only way back is
 * an unverified serial reset is not a recovery path. */
static int sheng_control_arg = -1, sheng_control_reboot_arg = -1;
static int sheng_boot_arg_flag(const char *name)
{
    int value = 0;
    return PE_parse_boot_argn(name, &value, sizeof value) && value == 1;
}
static int sheng_control_allowed(void)
{
    if (sheng_control_arg < 0) sheng_control_arg = sheng_boot_arg_flag("cdc-control");
    return sheng_control_arg;
}
static int sheng_control_reboot_allowed(void)
{
    if (sheng_control_reboot_arg < 0)
        sheng_control_reboot_arg = sheng_boot_arg_flag("cdc-control-reboot");
    return sheng_control_reboot_arg;
}

/* The platform callback ABI is unchanged from Darwin22 IOPlatformExpert.h.
 * Only the control opt-in may atomically install into this NULL global. */
extern int (*PE_halt_restart)(unsigned int);

static uint8_t usb_dma[DWC3_DMA_BYTES] __attribute__((aligned(DWC3_DMA_ALIGNMENT)));
static uint8_t usb_tables[QUSB_DOMAIN_PT_BYTES] __attribute__((aligned(PAGE_BYTES)));
static uint8_t usb_context[NATIVE_CONTEXT_BYTES] __attribute__((aligned(DWC3_CONTEXT_ALIGNMENT)));
static volatile unsigned int usb_busy;
static volatile unsigned int usb_claimed;
static volatile unsigned int usb_diag_enabled, usb_diag_checkpoint, usb_diag_resetting, usb_diag_target;
static volatile unsigned int usb_diag_mode, usb_diag_polling;
static uint8_t usb_log_bytes[SOC_USB_LOG_BUFFER_BYTES];
static struct soc_usb_buffer usb_log_buffer = {
    .data = usb_log_bytes, .capacity = sizeof(usb_log_bytes)
};
static uint64_t usb_log_replayed, usb_log_loss_reported;
static struct {
    struct qcom_usb_debug_status status;
    vm_offset_t gcc_va, usb_va, smmu_va;
    struct dwc3 *core;
    QUSB_DOMAIN_LEASE lease;
    QUSB_DOMAIN_PLATFORM domain_platform;
    uint64_t deadline;
    unsigned int deadline_active, deadline_expired, core_initialized;
    QUSB_INHERITED inherited;
    struct dwc3_snapshot snapshot;
    unsigned int inherited_valid, snapshot_valid;
    unsigned int boot_step, cold_stage, cold_result;
} native;
static struct {
    struct sxnu_control_parser parser;
    struct sxnu_control_state state;
    uint64_t seed;
} usb_control_context;
static volatile unsigned int control_started, control_enabled;
static volatile unsigned int control_hook_owned, control_reboot_requested;
static volatile unsigned int control_reboot_taken, control_reboot_armed;
static volatile uint32_t control_rejected, control_reply_count, control_failures;
static volatile uint32_t control_reboot_seq, control_reboot_generation;
static volatile uint32_t control_reboot_verb;
static volatile uint64_t control_reboot_session;

static void platform_smc_reset(void) __attribute__((noreturn));
static int qcom_usb_control_halt_restart(unsigned int type);
static int qcom_usb_sheng_fastboot(char *text, unsigned int capacity);

static void bytes_zero(void *pointer, size_t bytes)
{
    volatile uint8_t *p = pointer;
    while (bytes--) *p++ = 0;
}
static void bytes_copy(void *to, const void *from, size_t bytes)
{
    volatile uint8_t *d = to;
    const volatile uint8_t *s = from;
    while (bytes--) *d++ = *s++;
}
static uint64_t counter(void)
{
    uint64_t value;
    /* Match XNU nonspeculative_timebase and the hardware-qualified UEFI
     * TimerLib: intervals use CNTVCT with CNTFRQ, not the physical counter. */
    __asm__ volatile("isb\nmrs %0, cntvct_el0" : "=r"(value) :: "memory");
    return value;
}
static void diag_reset(unsigned int seconds);
static void platform_smc_reset(void)
{
    /* Existing hardware-qualified final reset sequence. The diagnostic path
     * and the opted-in control callback share this exact clobber contract. */
#if QUD_PSCI_SMC_RESET
    __asm__ volatile("movz w0, #9\nmovk w0, #0x8400, lsl #16\n"
                     "mov x1, xzr\nmov x2, xzr\nmov x3, xzr\ndsb sy\nsmc #0"
                     ::: "x0", "x1", "x2", "x3", "x4", "x5", "x6", "x7",
                         "x8", "x9", "x10", "x11", "x12", "x13", "x14", "x15",
                         "x16", "x17", "memory");
#endif
    for (;;) __asm__ volatile("wfe" ::: "memory");
}
static int qcom_usb_control_halt_restart(unsigned int type)
{
    if (type == CONTROL_PE_RESTART_CPU &&
        __atomic_load_n(&control_reboot_requested, __ATOMIC_ACQUIRE) &&
        __atomic_load_n(&control_reboot_armed, __ATOMIC_ACQUIRE))
        platform_smc_reset();
    return -1;
}
static void diag_checkpoint(unsigned int checkpoint)
{
    if (!usb_diag_enabled) return;
    usb_diag_checkpoint = checkpoint;
    native.status.diag_checkpoint = checkpoint;
    __asm__ volatile("dsb ishst" ::: "memory");
    if (usb_diag_target == checkpoint) diag_reset(0);
}
static void diag_reset(unsigned int seconds)
{
    uint64_t frequency, start, ticks;
    if (!usb_diag_enabled) return;
    /* Standalone early-panic path: no CPU-data, USB guard, EFI or deadline
     * dependency. A second panic while timing goes directly to reset. */
    __asm__ volatile("msr daifset, #15" ::: "memory");
    if (__atomic_exchange_n(&usb_diag_resetting, 1u, __ATOMIC_RELAXED)) seconds = 0;
    __asm__ volatile("mrs %0, cntfrq_el0" : "=r"(frequency));
    /* Probe204 uses the separately device-verified 19.2MHz reference so
     * an incorrect advertised CNTFRQ cannot corrupt its own classification. */
    if (usb_diag_mode == 204u) frequency = UINT64_C(19200000);
    if (frequency >= 1000u && frequency <= COUNTER_MAX_FREQUENCY && seconds <= 256u) {
        start = counter(); ticks = frequency * seconds;
        while (counter() - start < ticks) __asm__ volatile("yield" ::: "memory");
    }
    platform_smc_reset();
}
static void barrier(void *cookie)
{
    (void)cookie;
    __asm__ volatile("dsb sy" ::: "memory");
}
static int deadline_expired(void)
{
    if (native.deadline_active && counter() >= native.deadline) {
        native.deadline_expired = 1;
        return 1;
    }
    return 0;
}
/* sheng: the same guard, but it says why it failed. The worker needs that: a
 * refused snapshot is not a phase, and reporting one as NOT_INITIALIZED is what
 * made the first worker exit before the transport had ever been asked. */
static int acquire_why(uint64_t *saved_daif)
{
    if (cpu_number() != boot_cpu_id) return QCOM_USB_SNAPSHOT_WRONG_CPU;
    __asm__ volatile("mrs %0, daif\nmsr daifset, #3" : "=r"(*saved_daif) :: "memory");
    if (__atomic_exchange_n(&usb_busy, 1u, __ATOMIC_ACQUIRE)) {
        __asm__ volatile("msr daif, %0" :: "r"(*saved_daif) : "memory");
        return QCOM_USB_SNAPSHOT_BUSY;
    }
    return QCOM_USB_SNAPSHOT_OK;
}
static int acquire(uint64_t *saved_daif)
{
    return acquire_why(saved_daif) == QCOM_USB_SNAPSHOT_OK;
}
static void release(uint64_t saved_daif)
{
    __atomic_store_n(&usb_busy, 0u, __ATOMIC_RELEASE);
    __asm__ volatile("msr daif, %0" :: "r"(saved_daif) : "memory");
}
static size_t backlog_write(const void *bytes, size_t count)
{
    uint64_t flags;
    size_t accepted;
    /* No CPU-data access: console hooks may run before PE_init_kprintf.
     * Local IRQ/FIQ masking prevents self-interruption inside the ring guard;
     * other CPUs and recursive producers never spin waiting for this CPU. */
    __asm__ volatile("mrs %0, daif\nmsr daifset, #3" : "=r"(flags) :: "memory");
    accepted = soc_usb_buffer_write(&usb_log_buffer, bytes, count);
    __asm__ volatile("msr daif, %0" :: "r"(flags) : "memory");
    return accepted;
}
static size_t backlog_sink(void *cookie, const void *bytes, size_t count)
{
    (void)cookie;
    return dwc3_queue(native.core, bytes, count);
}
static void backlog_drain_owned(void)
{
    size_t free_bytes = DWC3_TX_BYTES - dwc3_queued(native.core);
    /* usb_busy already owns DWC3 and masks local IRQ/FIQ. Only queue CPU
     * memory while the backlog guard is held; MMIO is serviced afterwards. */
    if (free_bytes)
        usb_log_replayed += soc_usb_buffer_drain(&usb_log_buffer, backlog_sink, 0, free_bytes);
}
static void buffer_status_owned(void)
{
    native.status.buffer_capacity = sizeof(usb_log_bytes);
    native.status.buffer_pending = soc_usb_buffer_pending(&usb_log_buffer);
    native.status.buffer_high_water = __atomic_load_n(&usb_log_buffer.high_water, __ATOMIC_RELAXED);
    native.status.buffer_accepted = __atomic_load_n(&usb_log_buffer.accepted, __ATOMIC_RELAXED);
    native.status.buffer_overflow = __atomic_load_n(&usb_log_buffer.overflow, __ATOMIC_RELAXED);
    native.status.buffer_contended = __atomic_load_n(&usb_log_buffer.contended, __ATOMIC_RELAXED);
    native.status.buffer_replayed = usb_log_replayed;
    native.status.transport_pending = native.core_initialized ? dwc3_queued(native.core) : 0;
    native.status.dropped = soc_usb_buffer_dropped(&usb_log_buffer) +
                           (native.core_initialized ? dwc3_dropped(native.core) : 0);
    native.status.rx_pending = native.core_initialized ? (uint32_t)dwc3_rx_pending(native.core) : 0;
    native.status.rx_overflow = native.core_initialized ? dwc3_rx_overflow(native.core) : 0;
    native.status.rx_generation = native.core_initialized ? dwc3_rx_generation(native.core) : 0;
    native.status.control_enabled = __atomic_load_n(&control_enabled, __ATOMIC_ACQUIRE);
    native.status.control_hook_owned = __atomic_load_n(&control_hook_owned, __ATOMIC_ACQUIRE);
    native.status.control_rejected = __atomic_load_n(&control_rejected, __ATOMIC_RELAXED);
    native.status.control_replies = __atomic_load_n(&control_reply_count, __ATOMIC_RELAXED);
    native.status.control_reboot_state = !__atomic_load_n(&control_reboot_requested, __ATOMIC_ACQUIRE) ? 0u :
        (__atomic_load_n(&control_reboot_taken, __ATOMIC_ACQUIRE) ? 2u : 1u);
}
static char *append_text(char *to, const char *text)
{
    while (*text) *to++ = *text++;
    return to;
}
static char *append_decimal(char *to, uint64_t value)
{
    char digits[20];
    unsigned int n = 0;
    do { digits[n++] = (char)('0' + value % 10u); value /= 10u; } while (value);
    while (n) *to++ = digits[--n];
    return to;
}
/* Small in-band accounting records use no printf/console recursion. */
static size_t loss_record(char *text, int final)
{
    char *p = append_text(text, final ? "\nQCOM USB DRAIN pending=0" : "\nQCOM USB LOSS");
    p = append_text(p, " overflow=");
    p = append_decimal(p, __atomic_load_n(&usb_log_buffer.overflow, __ATOMIC_RELAXED));
    p = append_text(p, " contention=");
    p = append_decimal(p, __atomic_load_n(&usb_log_buffer.contended, __ATOMIC_RELAXED));
    p = append_text(p, " transport=");
    p = append_decimal(p, dwc3_dropped(native.core));
    *p++ = '\n';
    return (size_t)(p - text);
}
static void loss_notice_owned(void)
{
    char text[160];
    size_t bytes;
    uint64_t dropped = soc_usb_buffer_dropped(&usb_log_buffer) + dwc3_dropped(native.core);
    if (dropped == usb_log_loss_reported || soc_usb_buffer_pending(&usb_log_buffer)) return;
    bytes = loss_record(text, 0);
    if (DWC3_TX_BYTES - dwc3_queued(native.core) >= bytes &&
        dwc3_queue(native.core, text, bytes) == bytes) usb_log_loss_reported = dropped;
}
static void fail(unsigned int error, int core_result)
{
    native.status.error = error;
    native.status.core_result = core_result;
    native.status.phase = QCOM_USB_DEBUG_REFUSED;
    native.status.dma_lease_active = native.lease.active;
}
static int in_range(uint64_t address, uint64_t base, uint64_t bytes)
{
    return !(address & 3u) && address >= base && address - base <= bytes - 4;
}
static volatile uint32_t *mmio(uint64_t physical)
{
    vm_offset_t base = 0;
    uint64_t offset = 0;
    if (in_range(physical, QUSB_GCC_BASE, GCC_BYTES)) {
        base = native.gcc_va; offset = physical - QUSB_GCC_BASE;
    } else if (in_range(physical, QUSB_DWC3_BASE, USB_BYTES)) {
        base = native.usb_va; offset = physical - QUSB_DWC3_BASE;
    } else if (in_range(physical, QUSB_SMMU_BASE, QUSB_SMMU_BYTES)) {
        base = native.smmu_va; offset = physical - QUSB_SMMU_BASE;
    }
    if (!base) {
        native.status.io_failed = 1;
        native.status.error = QCOM_USB_DEBUG_CALLBACK_RANGE_FAILED;
        return 0;
    }
    return (volatile uint32_t *)(uintptr_t)(base + offset);
}
static int physical_read(void *cookie, QUSB_U64 address, QUSB_U32 *value)
{
    volatile uint32_t *p;
    (void)cookie;
    if (!value || deadline_expired()) {
        native.status.io_failed = 1;
        return 0;
    }
    p = mmio(address);
    if (!p) return 0;
    barrier(0); *value = *p; barrier(0);
    return 1;
}
static int physical_write(void *cookie, QUSB_U64 address, QUSB_U32 value)
{
    volatile uint32_t *p;
    (void)cookie;
    if (deadline_expired()) { native.status.io_failed = 1; return 0; }
    /* Only USB registers or shared-policy-approved selected-domain registers
     * can be written. Private CB, local TLB and exact SID40 SMR/S2CR writes
     * must match the recorded phase/value. Global SMMU/GCC writes are denied. */
    if (!in_range(address, QUSB_DWC3_BASE, USB_BYTES) &&
        !in_range(address, QUSB_SMMU_BASE, QUSB_SMMU_BYTES)) {
        native.status.io_failed = 1;
        native.status.error = QCOM_USB_DEBUG_CALLBACK_RANGE_FAILED;
        return 0;
    }
    if (in_range(address, QUSB_SMMU_BASE, QUSB_SMMU_BYTES) &&
        !QcomUsbDomainWriteAllowed(&native.lease, address, value, 4)) {
        native.status.io_failed = 1;
        native.status.error = QCOM_USB_DEBUG_CALLBACK_RANGE_FAILED;
        return 0;
    }
    if (in_range(address, QUSB_SMMU_BASE, QUSB_SMMU_BYTES)) {
        QUSB_U32 cr0;
        if (!physical_read(0, QUSB_SMMU_BASE, &cr0) ||
            (cr0 & 0x409u) != (native.lease.original_cr0 & 0x409u)) {
            native.status.io_failed = 1;
            native.status.error = QCOM_USB_DEBUG_CALLBACK_RANGE_FAILED;
            return 0;
        }
    }
    p = mmio(address);
    if (!p) return 0;
    barrier(0); *p = value; barrier(0);
    return 1;
}
static int physical_read64(void *cookie, QUSB_U64 address, QUSB_U64 *value)
{
    volatile QUSB_U64 *p;
    (void)cookie;
    if (!value || (address & 7u) || address < QUSB_SMMU_BASE ||
        address - QUSB_SMMU_BASE > QUSB_SMMU_BYTES - 8u || !native.smmu_va || deadline_expired()) {
        native.status.io_failed = 1;
        native.status.error = QCOM_USB_DEBUG_CALLBACK_RANGE_FAILED;
        return 0;
    }
    p = (volatile QUSB_U64 *)(uintptr_t)(native.smmu_va + address - QUSB_SMMU_BASE);
    barrier(0); *value = *p; barrier(0);
    return 1;
}
static int physical_write64(void *cookie, QUSB_U64 address, QUSB_U64 value)
{
    volatile QUSB_U64 *p;
    QUSB_U32 cr0;
    (void)cookie;
    if ((address & 7u) || address < QUSB_SMMU_BASE ||
        address - QUSB_SMMU_BASE > QUSB_SMMU_BYTES - 8u || !native.smmu_va || deadline_expired() ||
        !QcomUsbDomainWriteAllowed(&native.lease, address, value, 8) ||
        !physical_read(0, QUSB_SMMU_BASE, &cr0) ||
        (cr0 & 0x409u) != (native.lease.original_cr0 & 0x409u)) {
        native.status.io_failed = 1;
        native.status.error = QCOM_USB_DEBUG_CALLBACK_RANGE_FAILED;
        return 0;
    }
    /* One aligned volatile 64-bit access: never split a high TTBR into two
     * 32-bit writes with an intermediate truncated translation-table base. */
    p = (volatile QUSB_U64 *)(uintptr_t)(native.smmu_va + address - QUSB_SMMU_BASE);
    barrier(0); *p = value; barrier(0);
    return 1;
}
static uint32_t core_read(void *cookie, uint32_t offset)
{
    QUSB_U32 value;
    if (offset >= USB_BYTES || (offset & 3u) ||
        !physical_read(cookie, QUSB_DWC3_BASE + offset, &value)) return UINT32_MAX;
    if (usb_diag_polling && usb_diag_mode == 201u && offset == 0xc40cu)
        diag_reset(value == 0u ? 0u : (value <= 4096u && !(value & 3u)) ? 4u : 8u);
    return value;
}
static void core_write(void *cookie, uint32_t offset, uint32_t value)
{
    if (offset >= USB_BYTES || (offset & 3u)) {
        native.status.io_failed = 1;
        native.status.error = QCOM_USB_DEBUG_CALLBACK_RANGE_FAILED;
        return;
    }
    (void)physical_write(cookie, QUSB_DWC3_BASE + offset, value);
}
static void delay_us(void *cookie, uint32_t usec)
{
    uint64_t start, ticks, iterations;
    (void)cookie;
    if (!usec || deadline_expired()) return;
    /* Core and qualification delays are 1us or 1ms; refuse unbounded input. */
    if (usec > 10000u || !native.status.counter_frequency) {
        native.status.io_failed = 1;
        return;
    }
    start = counter();
    ticks = (native.status.counter_frequency * usec + 999999u) / 1000000u;
    iterations = (uint64_t)usec * 1024u + 1024u;
    while (counter() - start < ticks && iterations--) {
        if (deadline_expired()) return;
        __asm__ volatile("yield" ::: "memory");
    }
    if (counter() - start < ticks) native.status.io_failed = 1;
}
static int cache_sync(void *cpu, size_t bytes, enum dwc3_sync_direction direction,
                       const void *arena, size_t arena_bytes)
{
    uintptr_t address = (uintptr_t)cpu, start, end;
    uintptr_t base = (uintptr_t)arena;
    size_t line = (size_t)native.status.cache_line;
    if (!bytes) return 1;
    if (!line || address < base || address - base >= arena_bytes ||
        bytes > arena_bytes - (address - base)) {
        native.status.io_failed = 1;
        native.status.error = QCOM_USB_DEBUG_CALLBACK_RANGE_FAILED;
        return 0;
    }
    start = address & ~(line - 1u);
    end = (address + bytes + line - 1u) & ~(line - 1u);
    for (; start < end; start += line) {
        if (direction == DWC3_TO_DEVICE)
            __asm__ volatile("dc cvac, %0" :: "r"(start) : "memory");
        else
            __asm__ volatile("dc ivac, %0" :: "r"(start) : "memory");
    }
    barrier(0);
    return 1;
}
static void dma_sync(void *cookie, void *cpu, size_t bytes,
                     enum dwc3_sync_direction direction)
{
    (void)cookie;
    if (usb_diag_polling && usb_diag_mode == 202u && direction == DWC3_FROM_DEVICE)
        diag_reset(0);
    if (cache_sync(cpu, bytes, direction, usb_dma, sizeof(usb_dma)) &&
        usb_diag_polling && usb_diag_mode == 203u && direction == DWC3_FROM_DEVICE)
        diag_reset(0);
}
static int clean_tables(void *cookie, void *cpu, QUSB_U32 bytes)
{
    (void)cookie;
    if (deadline_expired()) return 0;
    return cache_sync(cpu, bytes, DWC3_TO_DEVICE, usb_tables, sizeof(usb_tables));
}
static void core_trace(void *cookie, enum dwc3_trace event, uint32_t a, uint32_t b)
{
    (void)cookie;
    native.status.last_trace = (uint32_t)event;
    native.status.trace_a = a; native.status.trace_b = b;
    native.status.traces++;
}
static int halt_inherited(void)
{
    QUSB_U32 control, status;
    unsigned int i;
    if (!physical_read(0, QUSB_DWC3_BASE + USB_DCTL, &control) ||
        !physical_write(0, QUSB_DWC3_BASE + USB_DCTL, control & ~USB_RUN_STOP)) return 0;
    for (i = 0; i < 10000u; i++) {
        if (!physical_read(0, QUSB_DWC3_BASE + USB_DCTL, &control) ||
            !physical_read(0, QUSB_DWC3_BASE + USB_DSTS, &status)) return 0;
        if (!(control & USB_RUN_STOP) && (status & USB_HALTED)) return 1;
        delay_us(0, 1);
    }
    return 0;
}
static int restore_lease(void)
{
    QUSB_DOMAIN_RESULT result;
    if (!native.lease.active) return 1;
    if (!halt_inherited()) return 0;
    result = QcomUsbDomainRestore(&native.domain_platform, &native.lease);
    native.status.restore_result = (uint32_t)result;
    native.status.dma_lease_active = native.lease.active;
    native.status.domain_stage = native.lease.stage;
    native.status.domain_last_address = native.lease.last_address;
    native.status.domain_last_expected = native.lease.last_expected;
    native.status.domain_last_readback = native.lease.last_readback;
    return result == QusbDomainOkay;
}
static int acquire_vbus(void)
{
    QUSB_U32 saved, check;
    if (!halt_inherited() ||
        !physical_read(0, QUSB_DWC3_BASE + USB_HS_PHY_CTRL, &saved)) return 0;
    native.status.vbus_saved = saved;
    if ((saved & USB_SW_VBUS_MASK) == USB_SW_VBUS_MASK) return 1;
    /* The pinned dwc3-msm-core.c uses QSCRATCH software session-valid/VBUS.
     * Mark ownership before a write because even a failed readback can leave
     * a side effect. Only these two bits will be restored after a proven halt. */
    native.status.vbus_owned = 1;
    if (!physical_write(0, QUSB_DWC3_BASE + USB_HS_PHY_CTRL, saved | USB_SW_VBUS_MASK) ||
        !physical_read(0, QUSB_DWC3_BASE + USB_HS_PHY_CTRL, &check)) return 0;
    return (check & USB_SW_VBUS_MASK) == USB_SW_VBUS_MASK;
}
static int restore_vbus(void)
{
    QUSB_U32 current, wanted, check;
    if (!native.status.vbus_owned) return 1;
    if (!halt_inherited() ||
        !physical_read(0, QUSB_DWC3_BASE + USB_HS_PHY_CTRL, &current)) return 0;
    /* Preserve all unrelated bits. If our failed set never took effect, the
     * original selected bits already prove no restoration write is needed. */
    if ((current & USB_SW_VBUS_MASK) == (native.status.vbus_saved & USB_SW_VBUS_MASK)) {
        native.status.vbus_owned = 0;
        return 1;
    }
    if ((current & USB_SW_VBUS_MASK) != USB_SW_VBUS_MASK) return 0;
    wanted = (current & ~USB_SW_VBUS_MASK) | (native.status.vbus_saved & USB_SW_VBUS_MASK);
    if (!physical_write(0, QUSB_DWC3_BASE + USB_HS_PHY_CTRL, wanted) ||
        !physical_read(0, QUSB_DWC3_BASE + USB_HS_PHY_CTRL, &check) ||
        (check & USB_SW_VBUS_MASK) != (wanted & USB_SW_VBUS_MASK)) return 0;
    native.status.vbus_owned = 0;
    return 1;
}
static int phy_core_halted(void)
{
    QUSB_U32 control, status;
    return physical_read(0, QUSB_DWC3_BASE + USB_DCTL, &control) &&
           physical_read(0, QUSB_DWC3_BASE + USB_DSTS, &status) &&
           !(control & USB_RUN_STOP) && (status & USB_HALTED);
}
static int acquire_phy(void)
{
    QUSB_U32 current, check;
    if (native.status.phy_owned || !phy_core_halted() ||
        !physical_read(0, QUSB_DWC3_BASE + USB_GUSB2PHYCFG, &current)) return 0;
    native.status.phy_saved = current & USB_PHY_KEEP_AWAKE_MASK;
    native.status.phy_applied = native.status.phy_restoring = 0;
    /* DT dis_u2_susphy requires bit6 clear. Holding bit8 clear is this
     * HS-only, non-LPM polling diagnostic's keep-awake policy. Save only the
     * selected controls and record a possible side effect before writing. */
    native.status.phy_owned = 1;
    if (!physical_write(0, QUSB_DWC3_BASE + USB_GUSB2PHYCFG,
                         current & ~USB_PHY_KEEP_AWAKE_MASK) ||
        !physical_read(0, QUSB_DWC3_BASE + USB_GUSB2PHYCFG, &check) ||
        (check & USB_PHY_KEEP_AWAKE_MASK)) return 0;
    native.status.phy_applied = 1;
    return 1;
}
static int restore_phy(void)
{
    QUSB_U32 current, selected, wanted, check;
    if (!native.status.phy_owned) return 1;
    if (native.status.stop_failed || native.status.vbus_owned || native.lease.active ||
        !phy_core_halted() ||
        !physical_read(0, QUSB_DWC3_BASE + USB_GUSB2PHYCFG, &current)) return 0;
    selected = current & USB_PHY_KEEP_AWAKE_MASK;
    if ((!native.status.phy_applied || native.status.phy_restoring) &&
        selected == native.status.phy_saved) {
        /* Failed acquire never changed the controls, or a prior restore
         * write completed despite its callback/readback failing. */
        native.status.phy_owned = native.status.phy_applied = native.status.phy_restoring = 0;
        return 1;
    }
    if (selected) return 0; /* Unexpected owner changed our active lease. */
    wanted = (current & ~USB_PHY_KEEP_AWAKE_MASK) | native.status.phy_saved;
    native.status.phy_restoring = 1;
    if (!physical_write(0, QUSB_DWC3_BASE + USB_GUSB2PHYCFG, wanted) ||
        !physical_read(0, QUSB_DWC3_BASE + USB_GUSB2PHYCFG, &check) ||
        (check & USB_PHY_KEEP_AWAKE_MASK) != native.status.phy_saved) return 0;
    native.status.phy_owned = native.status.phy_applied = native.status.phy_restoring = 0;
    return 1;
}
static int restore_after_failure(void)
{
    /* A failed stop must retain both leases and all static DMA buffers.
     * Never change VBUS or SMMU merely because another status bit looked idle. */
    if (native.status.stop_failed) return 0;
    if ((native.core_initialized && dwc3_stop(native.core)) || !halt_inherited()) {
        native.status.stop_failed = 1; return 0;
    }
    if (!restore_vbus() || !restore_lease() || !restore_phy()) return 0;
    return 1;
}
static int dma_addressable(uint64_t physical, size_t bytes, uint32_t width)
{
    uint64_t last;
    if (!bytes || width < 32u || width > 64u || physical > UINT64_MAX - (bytes - 1u)) return 0;
    last = physical + bytes - 1u;
    return width == 64u || (last >> width) == 0;
}
static int validate_static_pages(const uint8_t *arena, size_t arena_bytes, uint64_t *address)
{
    uint64_t base, physical;
    size_t offset;
    if (!arena_bytes || (arena_bytes & (PAGE_BYTES - 1u))) return 0;
    base = (uint64_t)ml_static_vtop((vm_offset_t)(uintptr_t)arena);
    if ((base & (PAGE_BYTES - 1u)) || base > UINT64_MAX - arena_bytes) return 0;
    for (offset = 0; offset < arena_bytes; offset += PAGE_BYTES) {
        physical = (uint64_t)ml_static_vtop((vm_offset_t)(uintptr_t)(arena + offset));
        if (physical != base + offset) return 0;
        physical = (uint64_t)ml_static_vtop((vm_offset_t)(uintptr_t)(arena + offset + PAGE_BYTES - 1));
        if (physical != base + offset + PAGE_BYTES - 1) return 0;
    }
    *address = base;
    return 1;
}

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
static int qcom_usb_debug_continue_locked(uint64_t flags, const QUSB_INHERITED *inherited_ptr);
static int qcom_usb_debug_await_enumeration(void);
int qcom_usb_debug_init(void)
{
    uint64_t flags, frequency, ctr;
    int enabled = 0, ret = 0;
    QUSB_RESULT result;
    QUSB_INHERITED inherited;
    if (native.status.phase == QCOM_USB_DEBUG_NOT_INITIALIZED) {
        int diagnostic = 0;
        if (QUD_PSCI_SMC_RESET &&
            PE_parse_boot_argn("qcom-usb-diag", &diagnostic, sizeof(diagnostic)) &&
            (diagnostic == 1 || diagnostic == 2 || (diagnostic >= 101 && diagnostic <= 119) ||
             (diagnostic >= 201 && diagnostic <= 205))) {
            usb_diag_enabled = 1;
            usb_diag_mode = (unsigned int)diagnostic;
            native.status.diag_enabled = 1;
            usb_diag_target = diagnostic >= 101 && diagnostic <= 119 ? (unsigned int)diagnostic - 100u : 0u;
            diag_checkpoint(QCOM_USB_DEBUG_DIAG_BEFORE_ACQUIRE);
            /* Mode2 measures this exact kernel/handoff path's zero-delay
             * reboot baseline before interpreting mode1's encoded delays. */
            if (diagnostic == 2) diag_reset(0);
        }
    }
    if (!acquire(&flags)) {
        if (usb_diag_enabled && native.status.phase == QCOM_USB_DEBUG_NOT_INITIALIZED) {
            fail(QCOM_USB_DEBUG_ACQUIRE_REFUSED, 0);
            diag_reset(12u + 4u * native.status.error);
        }
        return 0;
    }
    if (native.status.phase != QCOM_USB_DEBUG_NOT_INITIALIZED) {
        ret = native.status.phase == QCOM_USB_DEBUG_ACTIVE; goto out;
    }
    if (!PE_parse_boot_argn("qcom-usb-debug", &enabled, sizeof(enabled)) || enabled != 1) {
        native.status.phase = QCOM_USB_DEBUG_DISABLED; goto out;
    }
    /* The screen draws from the moment the console is asked for, including the
     * boots that end in a refusal: that text is the only record a photograph of
     * a failed boot can carry, and the backlog keeps everything printed. */
    usb_claimed = 1;
    native.status.phase = QCOM_USB_DEBUG_INSPECTING;
    diag_checkpoint(QCOM_USB_DEBUG_DIAG_AFTER_ACQUIRE);
    if (dwc3_context_bytes() > sizeof(usb_context)) {
        fail(QCOM_USB_DEBUG_CONTEXT_TOO_SMALL, 0); goto out;
    }
    diag_checkpoint(QCOM_USB_DEBUG_DIAG_COUNTER_CACHE);
    __asm__ volatile("mrs %0, cntfrq_el0" : "=r"(frequency));
    if (usb_diag_mode == 204u)
        diag_reset(frequency == UINT64_C(19200000) ? 0u :
                   frequency == UINT64_C(24000000) ? 4u :
                   frequency == UINT64_C(1000000000) ? 8u : 12u);
    if (frequency < 1000u || frequency > COUNTER_MAX_FREQUENCY) {
        fail(QCOM_USB_DEBUG_BAD_COUNTER, 0); goto out;
    }
    if (usb_diag_mode == 205u) {
        uint64_t v0 = counter(), p0, p1, vd, pd;
        unsigned int samples = 100000000u;
        __asm__ volatile("isb\nmrs %0, cntpct_el0" : "=r"(p0) :: "memory");
        while (samples-- && counter() - v0 < frequency / 4u) __asm__ volatile("yield" ::: "memory");
        __asm__ volatile("isb\nmrs %0, cntpct_el0" : "=r"(p1) :: "memory");
        vd = counter() - v0; pd = p1 - p0;
        /*4s=matching progress;8s=physical frozen;12s=different rate;
         *16s=virtual sampling budget exhausted. Waits use virtual time. */
        diag_reset(vd < frequency / 4u ? 16u : !pd ? 8u :
                   (pd > vd ? pd - vd : vd - pd) > vd / 10u ? 12u : 4u);
    }
    native.status.counter_frequency = frequency;
    __asm__ volatile("mrs %0, ctr_el0" : "=r"(ctr));
    native.status.cache_line = UINT64_C(4) << ((ctr >> 16) & 15u);
    if (native.status.cache_line > 64u || native.status.cache_line < 16u) {
        fail(QCOM_USB_DEBUG_CACHE_GRANULE_UNSUPPORTED, 0); goto out;
    }
    diag_checkpoint(QCOM_USB_DEBUG_DIAG_DATA_VTOP);
    if (!validate_static_pages(usb_dma, sizeof(usb_dma), &native.status.dma_pa)) {
        fail(QCOM_USB_DEBUG_DMA_NOT_CONTIGUOUS, 0); goto out;
    }
    diag_checkpoint(QCOM_USB_DEBUG_DIAG_TABLE_VTOP);
    if (!validate_static_pages(usb_tables, sizeof(usb_tables), &native.status.tables_pa)) {
        fail(QCOM_USB_DEBUG_TABLES_NOT_CONTIGUOUS, 0); goto out;
    }
    native.status.dma_iova = QUSB_DOMAIN_IOVA;
    diag_checkpoint(QCOM_USB_DEBUG_DIAG_MAP_GCC);
    native.gcc_va = ml_io_map((vm_offset_t)QUSB_GCC_BASE, GCC_BYTES);
    diag_checkpoint(QCOM_USB_DEBUG_DIAG_MAP_USB);
    native.usb_va = ml_io_map((vm_offset_t)QUSB_DWC3_BASE, USB_BYTES);
    diag_checkpoint(QCOM_USB_DEBUG_DIAG_MAP_SMMU);
    native.smmu_va = ml_io_map((vm_offset_t)QUSB_SMMU_BASE, QUSB_SMMU_BYTES);
    if (!native.gcc_va || !native.usb_va || !native.smmu_va) {
        fail(QCOM_USB_DEBUG_MAP_FAILED, 0); goto out;
    }
    diag_checkpoint(QCOM_USB_DEBUG_DIAG_INSPECT);
    result = QcomUsbInspectInherited(physical_read, 0, &inherited);
    native.status.qcom_result = (uint32_t)result;
    native.inherited = inherited;
    __atomic_store_n(&native.inherited_valid, 1u, __ATOMIC_RELEASE);
    if (result != QusbQualified) {
        int cold = 0;
        /* A collapsed USB power domain is what a slot boot leaves behind. This
         * pass runs under the early lock with interrupts masked, so it writes
         * nothing to GCC. Only a confirmed collapse with the explicit switch may
         * ask the board thread for power: a read failure, an unknown core, a clock
         * that stayed gated or a domain somebody already powered keeps its own
         * first error and is never reset. Park with the claim and the ring. */
        if (result == QusbPowerDomainOff &&
            PE_parse_boot_argn("cdc-cold-bringup", &cold, sizeof(cold)) && cold == 1) {
            native.status.phase = QCOM_USB_DEBUG_WAIT_POWER;
            native.status.error = QCOM_USB_DEBUG_OK;
            __atomic_store_n(&qcom_usb_debug_board_stage, 0u, __ATOMIC_RELEASE);
            __atomic_store_n(&qcom_usb_debug_board_state, QCOM_USB_BOARD_REQUESTED, __ATOMIC_RELEASE);
            goto out;
        }
        fail(QCOM_USB_DEBUG_INHERITED_STATE_REFUSED, 0);
        goto out;
    }
    /* Qualified. The power tree is up and the mappings exist, so the
     * sequence runs here for an inherited fastboot state and from
     * qcom_usb_debug_resume() after the board thread brought a collapsed
     * block up. */
    /* continue_locked releases the lock itself and returns 2 when the
     * core is started and the enumeration wait still has to run. */
    ret = qcom_usb_debug_continue_locked(flags, &inherited);
    if (ret == 2) ret = qcom_usb_debug_await_enumeration();
    return ret;
out:
    buffer_status_owned();
    release(flags);
    if (usb_diag_enabled && native.status.phase == QCOM_USB_DEBUG_REFUSED)
        diag_reset(12u + 4u * native.status.error);
    return ret;
}
/* The half of init() that only runs against a block that qualified. The lock
 * is held on entry and released here, before the enumeration wait: nothing is
 * re-entered, no mapping is made twice, and every DEVICE, halt, SMMU and DMA
 * check stays on the path. Returns 0 on failure and 2 when the core is
 * started and the enumeration wait still has to run. */
static int qcom_usb_debug_continue_locked(uint64_t flags, const QUSB_INHERITED *inherited_ptr)
{
    QUSB_INHERITED inherited = *inherited_ptr;
    const uint64_t frequency = native.status.counter_frequency;
    int ret = 0;
    QUSB_DOMAIN_RESULT domain_result;
    struct dwc3_platform platform;
    static const struct dwc3_identity identity = {
        QUD_USB_VID, QUD_USB_PID, "UniXNU", QUD_USB_PRODUCT, QUD_USB_SERIAL
    };
    diag_checkpoint(QCOM_USB_DEBUG_DIAG_GATES_WIDTH);
    /* GDSCR HW_CONTROL is bit1; CFG_GDSCR.POWER_UP_COMPLETE is a separate
     * register's bit16, already checked by QcomUsbInspectInherited. */
    if (inherited.gcc_gdscr & 3u) {
        fail(QCOM_USB_DEBUG_UNSTABLE_POWER_STATE, 0); goto out;
    }
    if (((inherited.gctl >> 12) & 3u) != 2u) {
        fail(QCOM_USB_DEBUG_CORE_NOT_DEVICE, 0); goto out;
    }
    {
        QUSB_U32 hwparams0;
        if (!physical_read(0, QUSB_DWC3_BASE + USB_GHWPARAMS0, &hwparams0)) {
            fail(QCOM_USB_DEBUG_DMA_WIDTH_UNSUPPORTED, 0); goto out;
        }
        native.status.hwparams0 = hwparams0;
        /* Linux drivers/usb/dwc3/core.h DWC3_GHWPARAMS0_AWIDTH and TI
         * SPRUHJ7A table3-91: bits31:24 are master address width in bits.
         * DWC3 sees only the fixed IOVA span. The domain backend separately
         * checks high physical DMA/table addresses against SMMU output width.
         * No truncation, identity mapping or BYPASS fallback is used. */
        native.status.dma_address_width = (hwparams0 >> 24) & 0xffu;
        if (!dma_addressable(native.status.dma_iova, sizeof(usb_dma), native.status.dma_address_width)) {
            fail(QCOM_USB_DEBUG_DMA_WIDTH_UNSUPPORTED, 0); goto out;
        }
    }
    diag_checkpoint(QCOM_USB_DEBUG_DIAG_HALT);
    if (!halt_inherited()) { fail(QCOM_USB_DEBUG_HALT_TIMEOUT, 0); goto out; }
    bytes_zero(&native.domain_platform, sizeof(native.domain_platform));
    native.domain_platform.read32 = physical_read;
    native.domain_platform.write32 = physical_write;
    native.domain_platform.read64 = physical_read64;
    native.domain_platform.write64 = physical_write64;
    native.domain_platform.barrier = barrier;
    native.domain_platform.delay_us = delay_us;
    native.domain_platform.clean_tables = clean_tables;
    diag_checkpoint(QCOM_USB_DEBUG_DIAG_DOMAIN);
    domain_result = QcomUsbDomainInstall(&native.domain_platform, usb_tables, native.status.tables_pa,
                                         sizeof(usb_tables), native.status.dma_pa, sizeof(usb_dma), &native.lease);
    native.status.domain_result = (uint32_t)domain_result;
    native.status.domain_stage = native.lease.stage;
    native.status.domain_bank = native.lease.cb;
    native.status.domain_slot = native.lease.index;
    native.status.domain_asid = native.lease.asid;
    native.status.domain_last_address = native.lease.last_address;
    native.status.domain_last_expected = native.lease.last_expected;
    native.status.domain_last_readback = native.lease.last_readback;
    native.status.dma_lease_active = native.lease.active;
    if (domain_result != QusbDomainOkay) {
        fail(QCOM_USB_DEBUG_DMA_REFUSED, 0); (void)restore_lease(); goto out;
    }
    diag_checkpoint(QCOM_USB_DEBUG_DIAG_VERIFY_DOMAIN);
    {
        QUSB_U32 sctlr, s2cr;
        if (!native.lease.active || native.status.io_failed ||
            native.lease.iova != native.status.dma_iova ||
            native.lease.dma_pa != native.status.dma_pa || native.lease.table_pa != native.status.tables_pa ||
            !in_range(native.lease.cb_base, QUSB_SMMU_BASE, QUSB_SMMU_BYTES) ||
            native.lease.index >= native.lease.stream_count ||
            !physical_read(0, native.lease.cb_base, &sctlr) || !(sctlr & 1u) ||
            !physical_read(0, QUSB_SMMU_BASE + 0xc00u + 4u * native.lease.index, &s2cr) ||
            ((s2cr >> 16) & 3u) != 0u || (s2cr & 0xffu) != native.lease.cb) {
            fail(QCOM_USB_DEBUG_DOMAIN_STATE_INVALID, 0); (void)restore_lease(); goto out;
        }
    }
    native.status.dma_mode = QCOM_USB_DEBUG_DMA_PRIVATE_TRANSLATED;
    diag_checkpoint(QCOM_USB_DEBUG_DIAG_VBUS);
    if (!acquire_phy()) {
        fail(QCOM_USB_DEBUG_PHY_LEASE_FAILED, 0); (void)restore_after_failure(); goto out;
    }
    if (!acquire_vbus()) {
        fail(QCOM_USB_DEBUG_VBUS_FAILED, 0); (void)restore_after_failure(); goto out;
    }
    bytes_zero(&platform, sizeof(platform));
    platform.read32 = core_read; platform.write32 = core_write;
    platform.delay_us = delay_us; platform.dma_sync = dma_sync;
    platform.barrier = barrier; platform.trace = core_trace;
    native.core = (struct dwc3 *)(void *)usb_context;
    diag_checkpoint(QCOM_USB_DEBUG_DIAG_CORE_INIT);
    ret = dwc3_init(usb_context, sizeof(usb_context), &platform, &identity, usb_dma,
                         native.status.dma_iova, sizeof(usb_dma));
    if (ret || native.status.io_failed) {
        fail(QCOM_USB_DEBUG_CORE_INIT_FAILED, ret); (void)restore_after_failure(); ret = 0; goto out;
    }
    native.core_initialized = 1;
    {
        static const char banner[] = "QCOM XNU USB CDC ACM v1\n";
        (void)backlog_write(banner, sizeof(banner) - 1);
    }
    diag_checkpoint(QCOM_USB_DEBUG_DIAG_CORE_START);
    ret = dwc3_start(native.core);
    if (ret || native.status.io_failed) {
        fail(QCOM_USB_DEBUG_CORE_START_FAILED, ret);
        (void)restore_after_failure(); ret = 0; goto out;
    }
    diag_checkpoint(QCOM_USB_DEBUG_DIAG_CORE_STARTED);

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

static int poll_owned(void)
{
    int ret;
    if (native.status.phase != QCOM_USB_DEBUG_ACTIVE) return 0;
    backlog_drain_owned();
    loss_notice_owned();
    ret = dwc3_poll(native.core, 1);
    native.status.poll_calls++;
    if (!(native.status.poll_calls & 31u)) {
        dwc3_snapshot(native.core, &native.snapshot);
        __atomic_store_n(&native.snapshot_valid, 1u, __ATOMIC_RELEASE);
    }
    native.status.last_poll_events = ret < 0 ? 0u : (uint32_t)ret;
    buffer_status_owned();
    if (ret < 0 || native.status.io_failed) {
        native.status.core_result = ret;
        native.status.error = native.deadline_active && native.deadline_expired ? QCOM_USB_DEBUG_DEADLINE_EXPIRED :
                                                      QCOM_USB_DEBUG_CORE_POLL_FAILED;
        native.status.phase = QCOM_USB_DEBUG_IO_FAILED;
        return 0;
    }
    return 1;
}
static uint64_t control_mix(uint64_t value)
{
    value ^= value >> 30;
    value *= UINT64_C(0xbf58476d1ce4e5b9);
    value ^= value >> 27;
    value *= UINT64_C(0x94d049bb133111eb);
    value ^= value >> 31;
    return value;
}
static void control_rotate_session_owned(void)
{
    qcom_usb_shot_cancel();
    uint64_t next = 0;
    unsigned int attempt;
    for (attempt = 0; attempt < 4u; attempt++) {
        usb_control_context.seed += UINT64_C(0x9e3779b97f4a7c15);
        next = control_mix(counter() ^ usb_control_context.seed);
        if (!next) next = UINT64_C(0x53584e55314b4559); /* "SXNU1KEY" */
        if (next != usb_control_context.state.session) break;
    }
    /* A transport generation change must never restart sequence numbering in
     * the same session. The bounded fallback also covers a theoretical mix
     * collision with the previous value. */
    if (next == usb_control_context.state.session)
        next = next == UINT64_MAX ? 1u : next + 1u;
    sxnu_control_state_reset(&usb_control_context.state, next,
                             usb_control_context.state.generation);
    sxnu_control_parser_reset(&usb_control_context.parser);
}
static size_t control_reply_queue(const char *reply, size_t bytes)
{
    uint8_t wire[SXNU_CONTROL_REPLY_BYTES + 1u];
    uint64_t flags;
    int queued = 0;
    if (!reply || !bytes || bytes > SXNU_CONTROL_REPLY_BYTES || !acquire(&flags)) return 0;
    if (native.status.phase == QCOM_USB_DEBUG_ACTIVE) {
        backlog_drain_owned();
        if (DWC3_TX_BYTES - dwc3_queued(native.core) >= bytes + 1u) {
            wire[0] = (uint8_t)'\n';
            bytes_copy(wire + 1u, reply, bytes);
            if (dwc3_queue(native.core, wire, bytes + 1u) == bytes + 1u) queued = 1;
        }
    }
    release(flags);
    if (queued) (void)__atomic_add_fetch(&control_reply_count, 1u, __ATOMIC_RELAXED);
    return queued ? bytes : 0;
}
static size_t control_reply_hello(char *reply, size_t capacity,
                                  const struct sxnu_control_frame *frame)
{
    struct sxnu_control_writer writer;
    sxnu_control_writer_init(&writer, reply, capacity);
    if (!sxnu_control_reply_start(&writer, usb_control_context.state.session, frame->seq,
                                  frame->verb, "OK") ||
        !sxnu_control_writer_text(&writer, " session=") ||
        !sxnu_control_writer_hex(&writer, usb_control_context.state.session,
                                 SXNU_CONTROL_SESSION_HEX) ||
        !sxnu_control_writer_text(&writer, " last_seq=") ||
        !sxnu_control_writer_hex(&writer, usb_control_context.state.last_seq,
                                 SXNU_CONTROL_SEQ_HEX) ||
        !sxnu_control_writer_text(&writer, " control=1")) return 0;
    return sxnu_control_reply_finish(&writer);
}
static size_t control_reply_ping(char *reply, size_t capacity,
                                 const struct sxnu_control_frame *frame,
                                 const struct qcom_usb_debug_status *status)
{
    struct sxnu_control_writer writer;
    sxnu_control_writer_init(&writer, reply, capacity);
    if (!sxnu_control_reply_start(&writer, frame->session, frame->seq, frame->verb, "OK") ||
        !sxnu_control_writer_text(&writer, " rx=") ||
        !sxnu_control_writer_decimal(&writer, status->rx_pending) ||
        !sxnu_control_writer_text(&writer, " rxo=") ||
        !sxnu_control_writer_decimal(&writer, status->rx_overflow) ||
        !sxnu_control_writer_text(&writer, " tx=") ||
        !sxnu_control_writer_decimal(&writer, status->transport_pending) ||
        !sxnu_control_writer_text(&writer, " poll=") ||
        !sxnu_control_writer_decimal(&writer, status->poll_calls)) return 0;
    return sxnu_control_reply_finish(&writer);
}
static size_t control_reply_status(char *reply, size_t capacity,
                                   const struct sxnu_control_frame *frame,
                                   const struct qcom_usb_debug_status *status)
{
    struct sxnu_control_writer writer;
    sxnu_control_writer_init(&writer, reply, capacity);
    if (!sxnu_control_reply_start(&writer, frame->session, frame->seq, frame->verb, "OK") ||
        !sxnu_control_writer_text(&writer, " usb=") ||
        !sxnu_control_writer_decimal(&writer, status->phase) ||
        !sxnu_control_writer_text(&writer, " er=") ||
        !sxnu_control_writer_decimal(&writer, status->error) ||
        !sxnu_control_writer_text(&writer, " rx=") ||
        !sxnu_control_writer_decimal(&writer, status->rx_pending) ||
        !sxnu_control_writer_text(&writer, " rxo=") ||
        !sxnu_control_writer_decimal(&writer, status->rx_overflow) ||
        !sxnu_control_writer_text(&writer, " tx=") ||
        !sxnu_control_writer_decimal(&writer, status->transport_pending) ||
        !sxnu_control_writer_text(&writer, " bp=") ||
        !sxnu_control_writer_decimal(&writer, status->buffer_pending) ||
        !sxnu_control_writer_text(&writer, " bo=") ||
        !sxnu_control_writer_decimal(&writer, status->buffer_overflow) ||
        !sxnu_control_writer_text(&writer, " poll=") ||
        !sxnu_control_writer_decimal(&writer, status->poll_calls) ||
        !sxnu_control_writer_text(&writer, " ev=") ||
        !sxnu_control_writer_decimal(&writer, status->last_poll_events) ||
        !sxnu_control_writer_text(&writer, " gen=") ||
        !sxnu_control_writer_decimal(&writer, status->rx_generation) ||
        !sxnu_control_writer_text(&writer, " rej=") ||
        !sxnu_control_writer_decimal(&writer, status->control_rejected)) return 0;
    return sxnu_control_reply_finish(&writer);
}
static size_t control_reply_reboot(char *reply, size_t capacity,
                                   const struct sxnu_control_frame *frame,
                                   const char *status, const char *reason)
{
    struct sxnu_control_writer writer;
    sxnu_control_writer_init(&writer, reply, capacity);
    if (!sxnu_control_reply_start(&writer, frame->session, frame->seq, frame->verb, status) ||
        !sxnu_control_writer_text(&writer, " state=") ||
        !sxnu_control_writer_text(&writer, reason)) return 0;
    return sxnu_control_reply_finish(&writer);
}
static void control_handle_frame(const struct sxnu_control_frame *frame,
                                 const struct qcom_usb_debug_status *status,
                                 uint32_t generation)
{
    enum sxnu_control_verb accepted = sxnu_control_accept(&usb_control_context.state, frame);
    char reply[SXNU_CONTROL_REPLY_BYTES];
    size_t reply_bytes = 0;
    int queued = 0;
    int reboot_accepted = 0;
    size_t shot_bytes = 0;

    if (accepted == SXNU_CONTROL_VERB_INVALID) {
        (void)__atomic_add_fetch(&control_rejected, 1u, __ATOMIC_RELAXED);
        return;
    }
    switch (accepted) {
    case SXNU_CONTROL_VERB_HELLO:
        reply_bytes = control_reply_hello(reply, sizeof(reply), frame);
        break;
    case SXNU_CONTROL_VERB_PING:
        reply_bytes = control_reply_ping(reply, sizeof(reply), frame, status);
        break;
    case SXNU_CONTROL_VERB_STATUS:
        reply_bytes = control_reply_status(reply, sizeof(reply), frame, status);
        break;
    case SXNU_CONTROL_VERB_SCREENSHOT: {
        struct qcom_usb_screenshot_info info;
        struct sxnu_control_writer writer;
        int result = __atomic_load_n(&control_reboot_requested, __ATOMIC_ACQUIRE) ?
                     -3 : qcom_usb_shot_capture(frame->seq);
        if (result != 1 || !qcom_usb_shot_info(&info)) {
            reply_bytes = control_reply_reboot(reply, sizeof(reply), frame, "ERR",
                result == -1 ? "unavailable" : result == -3 ? "busy" : "capture-failed");
            break;
        }
        sxnu_control_writer_init(&writer, reply, sizeof(reply));
        (void)sxnu_control_reply_start(&writer, frame->session, frame->seq, frame->verb, "OK");
        (void)sxnu_control_writer_text(&writer, " state=ready width=");
        (void)sxnu_control_writer_decimal(&writer, info.width);
        (void)sxnu_control_writer_text(&writer, " height=");
        (void)sxnu_control_writer_decimal(&writer, info.height);
        (void)sxnu_control_writer_text(&writer, " bytes=");
        (void)sxnu_control_writer_decimal(&writer, info.bytes);
        (void)sxnu_control_writer_text(&writer, " encoded=");
        (void)sxnu_control_writer_decimal(&writer, info.encoded_bytes);
        (void)sxnu_control_writer_text(&writer, " crc32=");
        (void)sxnu_control_writer_hex(&writer, info.crc32, 8);
        (void)sxnu_control_writer_text(&writer, " frame=");
        (void)sxnu_control_writer_decimal(&writer, info.frame);
        (void)sxnu_control_writer_text(&writer, info.rle ? " encoding=rle" : " encoding=rgb");
        reply_bytes = sxnu_control_reply_finish(&writer);
        break;
    }
    case SXNU_CONTROL_VERB_SHOTNEXT: {
        struct qcom_usb_screenshot_info info;
        struct sxnu_control_writer writer;
        uint8_t chunk[QUD_SCREENSHOT_CHUNK];
        uint32_t offset;
        if (!qcom_usb_shot_info(&info)) {
            reply_bytes = control_reply_reboot(reply, sizeof(reply), frame, "ERR", "noimage");
            break;
        }
        shot_bytes = qcom_usb_shot_peek(chunk, sizeof(chunk), &offset);
        if (!shot_bytes) {
            reply_bytes = control_reply_reboot(reply, sizeof(reply), frame, "ERR", "done");
            break;
        }
        sxnu_control_writer_init(&writer, reply, sizeof(reply));
        (void)sxnu_control_reply_start(&writer, frame->session, frame->seq, frame->verb, "OK");
        (void)sxnu_control_writer_text(&writer, " state=data frame=");
        (void)sxnu_control_writer_decimal(&writer, info.frame);
        (void)sxnu_control_writer_text(&writer, " offset=");
        (void)sxnu_control_writer_decimal(&writer, offset);
        (void)sxnu_control_writer_text(&writer, " data=");
        for (size_t i = 0; i < shot_bytes; ++i)
            (void)sxnu_control_writer_hex(&writer, chunk[i], 2);
        reply_bytes = sxnu_control_reply_finish(&writer);
        break;
    }
    case SXNU_CONTROL_VERB_REBOOT:
        if (!__atomic_load_n(&control_hook_owned, __ATOMIC_ACQUIRE))
            reply_bytes = control_reply_reboot(reply, sizeof(reply), frame, "ERR", "nohook");
        else if (__atomic_load_n(&control_reboot_requested, __ATOMIC_ACQUIRE) ||
                 __atomic_load_n(&control_reboot_taken, __ATOMIC_ACQUIRE))
            reply_bytes = control_reply_reboot(reply, sizeof(reply), frame, "ERR", "busy");
        else {
            reply_bytes = control_reply_reboot(reply, sizeof(reply), frame, "OK", "queued");
            reboot_accepted = 1;
        }
        break;
    case SXNU_CONTROL_VERB_REBOOT_FASTBOOT:
        /* No halt hook needed: the reset layer performs the restart itself. */
        if (!sheng_control_reboot_allowed())
            reply_bytes = control_reply_reboot(reply, sizeof reply, frame, "ERR", "disabled");
        else if (__atomic_load_n(&control_reboot_requested, __ATOMIC_ACQUIRE) ||
            __atomic_load_n(&control_reboot_taken, __ATOMIC_ACQUIRE))
            reply_bytes = control_reply_reboot(reply, sizeof reply, frame, "ERR", "busy");
        else {
            reply_bytes = control_reply_reboot(reply, sizeof reply, frame, "OK", "queued");
            reboot_accepted = 1;
        }
        break;
    default:
        return;
    }
    if (!reply_bytes) {
        (void)__atomic_add_fetch(&control_rejected, 1u, __ATOMIC_RELAXED);
        return;
    }
    queued = control_reply_queue(reply, reply_bytes) == reply_bytes;
    if (!queued || !sxnu_control_commit(&usb_control_context.state, frame, accepted)) {
        (void)__atomic_add_fetch(&control_rejected, 1u, __ATOMIC_RELAXED);
        return;
    }
    if (shot_bytes) (void)qcom_usb_shot_commit(shot_bytes);
    if ((accepted == SXNU_CONTROL_VERB_REBOOT ||
         accepted == SXNU_CONTROL_VERB_REBOOT_FASTBOOT) && reboot_accepted) {
        qcom_usb_shot_cancel();
        __atomic_store_n(&control_reboot_seq, frame->seq, __ATOMIC_RELAXED);
        __atomic_store_n(&control_reboot_session, frame->session, __ATOMIC_RELAXED);
        __atomic_store_n(&control_reboot_generation, generation, __ATOMIC_RELAXED);
        __atomic_store_n(&control_reboot_verb, (uint32_t)frame->verb, __ATOMIC_RELAXED);
        __atomic_store_n(&control_reboot_taken, 0u, __ATOMIC_RELAXED);
        __atomic_store_n(&control_reboot_armed, 0u, __ATOMIC_RELAXED);
        __atomic_store_n(&control_reboot_requested, 1u, __ATOMIC_RELEASE);
        if (accepted == SXNU_CONTROL_VERB_REBOOT_FASTBOOT) {
            char text[192];
            /* The ACK is at the tail of the transmit FIFO. Drain it inside a
             * bounded window first, or the restart tears the link down before
             * the host sees the reply. */
            (void)qcom_usb_debug_wait_drained(2000u);
            (void)qcom_usb_sheng_fastboot(text, (unsigned int)sizeof(text));
            /* Reaching this line means the restart was refused. */
            qcom_usb_debug_control_reboot_failed(-1);
        }
    }
}
static void control_service(const uint8_t *bytes, size_t count, uint32_t generation,
                            const struct qcom_usb_debug_status *status)
{
    size_t i;
    if (!__atomic_load_n(&control_enabled, __ATOMIC_ACQUIRE)) return;
    if (generation != usb_control_context.state.generation) {
        usb_control_context.state.generation = generation;
        control_rotate_session_owned();
    }
    for (i = 0; i < count; i++) {
        char line[SXNU_CONTROL_FRAME_BYTES];
        size_t line_bytes = 0;
        int complete = sxnu_control_parser_feed(&usb_control_context.parser, bytes[i], line,
                                                 sizeof(line), &line_bytes);
        if (complete > 0) {
            struct sxnu_control_frame frame;
            if (sxnu_control_parse(line, line_bytes, &frame))
                control_handle_frame(&frame, status, generation);
            else
                (void)__atomic_add_fetch(&control_rejected, 1u, __ATOMIC_RELAXED);
        } else if (complete < 0) {
            (void)__atomic_add_fetch(&control_rejected, 1u, __ATOMIC_RELAXED);
        }
    }
}
int qcom_usb_debug_control_start(void)
{
    uint64_t flags;
    unsigned int expected = 0;
    int (*halt_expected)(unsigned int) = 0;
    int installed;
    if (!__atomic_compare_exchange_n(&control_started, &expected, 1u, 0,
                                     __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE))
        return __atomic_load_n(&control_started, __ATOMIC_ACQUIRE) == 2u;
    if (!acquire(&flags)) {
        __atomic_store_n(&control_started, 0u, __ATOMIC_RELEASE);
        return 0;
    }
    if (native.status.phase != QCOM_USB_DEBUG_ACTIVE) {
        release(flags);
        __atomic_store_n(&control_started, 0u, __ATOMIC_RELEASE);
        return 0;
    }
    usb_control_context.seed = counter() ^
                               ((uint64_t)native.status.counter_frequency << 32) ^
                               UINT64_C(0x53584e554354524c);
    usb_control_context.state.generation = dwc3_rx_generation(native.core);
    control_rotate_session_owned();
    release(flags);
    installed = QUD_PSCI_SMC_RESET &&
                __atomic_compare_exchange_n(&PE_halt_restart, &halt_expected,
                  qcom_usb_control_halt_restart, 0, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE);
    __atomic_store_n(&control_hook_owned, installed ? 1u : 0u, __ATOMIC_RELEASE);
    __atomic_store_n(&control_enabled, 1u, __ATOMIC_RELEASE);
    __atomic_store_n(&control_started, 2u, __ATOMIC_RELEASE);
    return 1;
}
int qcom_usb_debug_control_take_reboot(void)
{
    unsigned int expected = 0;
    unsigned int claimed;
    if (!__atomic_load_n(&control_reboot_requested, __ATOMIC_ACQUIRE)) return 0;
    if (!__atomic_compare_exchange_n(&control_reboot_taken, &expected, 1u, 0,
                                     __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) return 0;
    if (__atomic_load_n(&control_reboot_requested, __ATOMIC_ACQUIRE)) return 1;
    /* A concurrent failure cleared the request after the initial load. Release
     * our now-empty claim so a later acknowledged REBOOT is not left busy. */
    claimed = 1u;
    (void)__atomic_compare_exchange_n(&control_reboot_taken, &claimed, 0u, 0,
                                      __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE);
    return 0;
}
int qcom_usb_debug_control_arm_reboot(void)
{
    uint64_t flags;
    uint32_t generation;
    int armed = 0;
    if (!__atomic_load_n(&control_hook_owned, __ATOMIC_ACQUIRE) ||
        !__atomic_load_n(&control_reboot_requested, __ATOMIC_ACQUIRE) ||
        !__atomic_load_n(&control_reboot_taken, __ATOMIC_ACQUIRE) || !acquire(&flags)) return 0;
    generation = __atomic_load_n(&control_reboot_generation, __ATOMIC_ACQUIRE);
    if (native.status.phase == QCOM_USB_DEBUG_ACTIVE && native.core_initialized &&
        dwc3_ready(native.core) && dwc3_rx_generation(native.core) == generation) {
        __atomic_store_n(&control_reboot_armed, 1u, __ATOMIC_RELEASE);
        armed = 1;
    }
    release(flags);
    return armed;
}
void qcom_usb_debug_control_reboot_failed(int result)
{
    struct sxnu_control_frame frame;
    struct sxnu_control_writer writer;
    char reply[SXNU_CONTROL_REPLY_BYTES];
    unsigned int requested;
    requested = __atomic_exchange_n(&control_reboot_requested, 0u, __ATOMIC_ACQ_REL);
    __atomic_store_n(&control_reboot_taken, 0u, __ATOMIC_RELEASE);
    __atomic_store_n(&control_reboot_armed, 0u, __ATOMIC_RELEASE);
    if (!requested) return;
    (void)__atomic_add_fetch(&control_failures, 1u, __ATOMIC_RELAXED);
    frame.session = __atomic_load_n(&control_reboot_session, __ATOMIC_RELAXED);
    frame.seq = __atomic_load_n(&control_reboot_seq, __ATOMIC_RELAXED);
    frame.verb = __atomic_load_n(&control_reboot_verb, __ATOMIC_RELAXED);
    frame.crc = 0;
    sxnu_control_writer_init(&writer, reply, sizeof(reply));
    if (sxnu_control_reply_start(&writer, frame.session, frame.seq, frame.verb, "ERR") &&
        sxnu_control_writer_text(&writer, " state=reboot result=") &&
        sxnu_control_writer_signed(&writer, result)) {
        size_t bytes = sxnu_control_reply_finish(&writer);
        if (bytes) (void)control_reply_queue(reply, bytes);
    }
}
/* sheng: one line, one ring append.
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
int qcom_usb_debug_wait_drained(unsigned int timeout_ms)
{
    mirror_flush();
    uint64_t start, ticks;
    if (timeout_ms > 10000u) timeout_ms = 10000u;
    if (!timeout_ms || !native.status.counter_frequency) return 0;
    start = counter();
    ticks = native.status.counter_frequency * timeout_ms / 1000u;
    for (;;) {
        uint64_t flags;
        int pending;
        if (!acquire(&flags)) return 0;
        if (native.status.phase != QCOM_USB_DEBUG_ACTIVE || !poll_owned()) {
            release(flags);
            return 0;
        }
        buffer_status_owned();
        pending = native.status.buffer_pending != 0 || native.status.transport_pending != 0;
        release(flags);
        if (!pending) return 1;
        if (counter() - start >= ticks) return 0;
        delay_us(0, 1000);
    }
}
size_t qcom_usb_debug_write(const void *bytes, size_t count)
{
    uint64_t flags;
    size_t accepted = 0;
    if (!bytes || !count || native.status.phase == QCOM_USB_DEBUG_DISABLED ||
        native.status.phase == QCOM_USB_DEBUG_STOPPED) return 0;
    accepted = mirror_append(bytes, count);
    if (native.status.phase != QCOM_USB_DEBUG_ACTIVE || !acquire(&flags)) return accepted;
    if (native.status.phase == QCOM_USB_DEBUG_ACTIVE) {
        (void)poll_owned();
        __atomic_fetch_add(&mirror_inline_polls, 1u, __ATOMIC_RELAXED);
        /* Explicit diagnostic mode uses a 1ms flush window for a ready host so
         * the last character remains observable if a later kernel path
         * stops servicing USB. One bounded core operation may extend it.
         * No-host and normal mode remain nonblocking. */
        if (usb_diag_enabled && native.status.phase == QCOM_USB_DEBUG_ACTIVE && dwc3_ready(native.core)) {
            uint64_t start = counter();
            unsigned int attempts = 128u;
            while (attempts-- && (dwc3_queued(native.core) || soc_usb_buffer_pending(&usb_log_buffer)) &&
                   counter() - start < native.status.counter_frequency / 1000u) {
                if (!poll_owned()) break;
                delay_us(0, 10);
            }
        }
    }
    release(flags); return accepted;
}
/* The kprintf mirror: assemble one byte, hand the ring one whole line. The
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
int qcom_usb_debug_poll_ex(void)
{
    uint64_t flags;
    uint8_t control_bytes[SXNU_CONTROL_WORK_BYTES];
    struct qcom_usb_debug_status control_status = {0};
    uint32_t generation = 0;
    size_t control_bytes_count = 0;
    int observed = 0, why;
    if (native.status.phase != QCOM_USB_DEBUG_ACTIVE) return QCOM_USB_SNAPSHOT_BAD_ARGUMENT;
    /* Start the control channel from the poll worker once the transport is
     * active: this keeps the kernel patch free of a second startup path. */
    if (!__atomic_load_n(&control_enabled, __ATOMIC_ACQUIRE) && sheng_control_allowed())
        (void)qcom_usb_debug_control_start();
    why = acquire_why(&flags);
    if (why != QCOM_USB_SNAPSHOT_OK) return why;
    (void)poll_owned();
    if (__atomic_load_n(&control_enabled, __ATOMIC_ACQUIRE) &&
        native.status.phase == QCOM_USB_DEBUG_ACTIVE) {
        buffer_status_owned();
        bytes_copy(&control_status, &native.status, sizeof(control_status));
        generation = dwc3_rx_generation(native.core);
        control_bytes_count = dwc3_read(native.core, control_bytes,
                                            sizeof(control_bytes));
        observed = 1;
    }
    release(flags);
    if (observed)
        control_service(control_bytes, control_bytes_count, generation, &control_status);
    return QCOM_USB_SNAPSHOT_OK;
}
void qcom_usb_debug_poll(void)
{
    (void)qcom_usb_debug_poll_ex();
}
void qcom_usb_debug_panic_prepare(void)
{
    /* An early panic can stall in platform/debugger handling before the final
     * spin hook. Diagnose PREPARING before entering those paths. */
    if (usb_diag_enabled && (native.status.phase == QCOM_USB_DEBUG_PREPARING ||
        (native.status.phase == QCOM_USB_DEBUG_NOT_INITIALIZED && usb_diag_checkpoint)))
        diag_reset(100u + 2u * usb_diag_checkpoint);
}
void qcom_usb_debug_panic_drain(void)
{
    mirror_panic_release();
    static const char end[] = "\nQCOM PANIC END\n";
    uint64_t flags, now;
    unsigned int iterations = 200000u, marker_queued = 0, announced = 0;
    char announcement[192];
    size_t announcement_bytes;
    if (usb_diag_enabled && (native.status.phase == QCOM_USB_DEBUG_PREPARING ||
        (native.status.phase == QCOM_USB_DEBUG_NOT_INITIALIZED && usb_diag_checkpoint)))
        diag_reset(100u + 2u * usb_diag_checkpoint);
    /* panic_spin_forever can precede CPU-data initialization. Inactive USB
     * must not call cpu_number(), touch MMIO or acquire a guard in that case. */
    if (native.status.phase != QCOM_USB_DEBUG_ACTIVE || !acquire(&flags)) return;
    if (native.status.phase != QCOM_USB_DEBUG_ACTIVE) goto out;
    {
        char *p = append_text(announcement, "\nQCOM USB PANIC pending_at_start=");
        p = append_decimal(p, soc_usb_buffer_pending(&usb_log_buffer) + dwc3_queued(native.core));
        p = append_text(p, " dropped_at_start=");
        p = append_decimal(p, soc_usb_buffer_dropped(&usb_log_buffer) + dwc3_dropped(native.core));
        p = append_text(p, " buffer_capacity=");
        p = append_decimal(p, sizeof(usb_log_bytes));
        *p++ = '\n';
        announcement_bytes = (size_t)(p - announcement);
    }
    now = counter();
    native.deadline = now + native.status.counter_frequency * 2u;
    if (native.deadline < now) goto out;
    native.deadline_expired = 0; native.deadline_active = 1;
    while (iterations-- && !deadline_expired()) {
        if (!announced && DWC3_TX_BYTES - dwc3_queued(native.core) >= announcement_bytes)
            announced = dwc3_queue(native.core, announcement, announcement_bytes) == announcement_bytes;
        /* End marker follows all queued bytes, and appears only after there
         * is room for the entire marker. Never partially queue it. */
        if (announced && !marker_queued && dwc3_queued(native.core) == 0 &&
            soc_usb_buffer_pending(&usb_log_buffer) == 0) {
            char text[160];
            size_t bytes = loss_record(text, 1);
            (void)dwc3_queue(native.core, text, bytes);
            marker_queued = dwc3_queue(native.core, end, sizeof(end) - 1) == sizeof(end) - 1;
        }
        if (!poll_owned()) break;
        if (marker_queued && dwc3_queued(native.core) == 0 &&
            soc_usb_buffer_pending(&usb_log_buffer) == 0) break;
        delay_us(0, 10);
    }
    native.deadline_active = 0;
    if (native.deadline_expired) {
        native.status.error = QCOM_USB_DEBUG_DEADLINE_EXPIRED;
        if (native.status.io_failed) native.status.phase = QCOM_USB_DEBUG_IO_FAILED;
    }
out:
    buffer_status_owned();
    release(flags);
    if (usb_diag_enabled) diag_reset(10);
}
int qcom_usb_debug_stop(void)
{
    mirror_flush();
    uint64_t flags;
    int ret = 0;
    if (native.status.phase != QCOM_USB_DEBUG_ACTIVE && native.status.phase != QCOM_USB_DEBUG_IO_FAILED &&
        !native.lease.active && !native.status.vbus_owned && !native.status.phy_owned) return 0;
    if (native.status.stop_failed) return 0;
    if (!acquire(&flags)) return 0;
    if (native.status.phase != QCOM_USB_DEBUG_ACTIVE && native.status.phase != QCOM_USB_DEBUG_IO_FAILED &&
        !native.lease.active && !native.status.vbus_owned && !native.status.phy_owned)
        goto out;
    native.deadline_active = 0;
    if ((native.core_initialized && dwc3_stop(native.core)) ||
        (!native.core_initialized && !halt_inherited())) {
        native.status.stop_failed = 1;
        fail(QCOM_USB_DEBUG_HALT_TIMEOUT, 0); goto out;
    }
    if (!restore_vbus() || !restore_lease() || !restore_phy()) { fail(QCOM_USB_DEBUG_RESTORE_FAILED, 0); goto out; }
    native.status.phase = QCOM_USB_DEBUG_STOPPED; ret = 1;
out:
    release(flags); return ret;
}
/* sheng: lock-free status summary for the board boot screen. No MMIO, no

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
    /* The panel is ten rows of about forty-four columns and drops what does
     * not fit, which used to cut off exactly the register data that explains a
     * failure. The hand-off therefore comes first: what the board answered,
     * which core resumed and what that core got, then the branch clock that
     * did not come up with the value written and read back. */
    p = sheng_unsigned(p, "bd=", __atomic_load_n(&qcom_usb_debug_board_state, __ATOMIC_RELAXED));
    p = sheng_signed(p, " stg=", (int)__atomic_load_n(&qcom_usb_debug_board_stage, __ATOMIC_RELAXED));
    p = sheng_signed(p, " rc=", (int)__atomic_load_n(&qcom_usb_debug_resume_rc, __ATOMIC_RELAXED));
    p = sheng_unsigned(p, " c=", __atomic_load_n(&qcom_usb_debug_resume_cpu, __ATOMIC_RELAXED));
    *p++ = '/';
    p = sheng_number(p, worker.boot_cpu);
    p = sheng_unsigned(p, " n=", __atomic_load_n(&qcom_usb_debug_resume_checks, __ATOMIC_RELAXED));
    p = sheng_text(p, " q=");
    p = sheng_number(p, __atomic_load_n(&qcom_usb_debug_qcc_before, __ATOMIC_RELAXED));
    *p++ = '>';
    p = sheng_number(p, native.status.qcom_result);
    *p++ = '\n';
    p = sheng_text(p, "cb ");
    p = sheng_number(p, __atomic_load_n(&qcom_usb_debug_cold_cbcr_index, __ATOMIC_RELAXED));
    p = sheng_hex32(p, " @", __atomic_load_n(&qcom_usb_debug_cold_cbcr_offset, __ATOMIC_RELAXED));
    p = sheng_hex32(p, " ", __atomic_load_n(&qcom_usb_debug_cold_cbcr_before, __ATOMIC_RELAXED));
    p = sheng_hex32(p, ">", __atomic_load_n(&qcom_usb_debug_cold_cbcr_after, __ATOMIC_RELAXED));
    p = sheng_unsigned(p, " w", __atomic_load_n(&qcom_usb_debug_cold_cbcr_waits, __ATOMIC_RELAXED));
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
        p = sheng_signed(p, " dwc3=", (int)__atomic_load_n(&native_usb_stats[0], __ATOMIC_RELAXED));
    }
    *p++ = '\n';
    p = sheng_text(p, "st=");
    p = sheng_number(p, native.status.phase);
    *p++ = ' ';
    p = sheng_text(p, sheng_phase_name(native.status.phase));
    p = sheng_unsigned(p, " err=", native.status.error);
    p = sheng_unsigned(p, " iof=", native.status.io_failed);
    p = sheng_unsigned(p, " step=", __atomic_load_n(&native.boot_step, __ATOMIC_RELAXED));
    *p++ = '\n';
    p = sheng_unsigned(p, "wk st=", worker.state);
    p = sheng_unsigned(p, " cpu=", worker.cpu_before_bind);
    *p++ = '/';
    p = sheng_number(p, worker.cpu_after_bind);
    p = sheng_unsigned(p, " tick=", worker.ticks);
    p = sheng_unsigned(p, " busy=", worker.poll_busy);
    p = sheng_unsigned(p, " poll=", native.status.poll_calls);
    *p++ = '\n';
    p = sheng_unsigned(p, "ok=", worker.poll_ok);
    p = sheng_unsigned(p, " wc=", worker.wrong_cpu);
    p = sheng_unsigned(p, " gap=", worker.max_gap_ms);
    for (i = 0; i < 5u; i++) {
        if (native.inherited.gcc_cbcr[i] & 1u) enabled |= 1u << i;
        /* CLK_OFF is bit 31, the enable bit is bit 0: a voted clock can run
         * with this CPU's enable bit clear, so both are reported apart. */
        if (native.inherited.gcc_cbcr[i] & 0x80000000u) gated |= 1u << i;
    }
    p = sheng_known_hex32(p, " enum=", inherited, enabled);
    p = sheng_known_hex32(p, " eoff=", inherited, gated);
    *p++ = '\n';
    p = sheng_known_number(p, "usb dtr=", snapshot, native.snapshot.dtr);
    p = sheng_known_number(p, " cfg=", snapshot, native.snapshot.configured);
    p = sheng_known_number(p, " ep=", snapshot, native.snapshot.enabled_endpoints);
    p = sheng_unsigned(p, " phy=", native.status.phy_owned);
    p = sheng_unsigned(p, " vbus=", native.status.vbus_owned);
    *p++ = '\n';
    p = sheng_unsigned(p, "log pnd=", soc_usb_buffer_pending(&usb_log_buffer));
    p = sheng_unsigned(p, " ovf=", soc_usb_buffer_dropped(&usb_log_buffer) +
                                    (native.core_initialized ? dwc3_dropped(native.core) : 0));
    p = sheng_unsigned(p, " ctn=", __atomic_load_n(&usb_log_buffer.contended, __ATOMIC_RELAXED));
    p = sheng_unsigned(p, " mll=", __atomic_load_n(&mirror_lost, __ATOMIC_RELAXED));
    *p++ = '\n';
    p = sheng_unsigned(p, "smmu dom=", native.status.domain_result);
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
void qcom_usb_debug_get_status(struct qcom_usb_debug_status *status)
{
    uint64_t flags;
    if (!status || !acquire(&flags)) return;
    buffer_status_owned();
    bytes_copy(status, &native.status, sizeof(*status)); release(flags);
}
