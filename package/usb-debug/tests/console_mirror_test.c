/* Host test for the sheng console line assembler.
 *
 * The real assembler lives in the generated transport source, because the
 * pinned module may not be edited: scripts/build-sheng-usb-debug.py inserts it.
 * This harness is compiled against an extraction of that generated code, with
 * the ring replaced by a recorder, so the rules the hardware relies on are
 * checked without a kernel:
 *
 *   - a line reaches the ring in one append, never one byte at a time;
 *   - a refused append is retried, and only a refusal that persists is counted
 *     as lost;
 *   - a full buffer is the ring's own overflow, not a mirror loss;
 *   - a line longer than the assembler splits at the buffer boundary and loses
 *     nothing;
 *   - panic entry still publishes the partial line.
 *
 * The extraction is done by scripts/check-sheng-console-mirror-host.py, which
 * replaces the ARM "yield" hint with nothing so the same source builds on the
 * host.
 */
#include <stdio.h>
#include <stdint.h>
#include <stddef.h>
#include <string.h>

/* ---- stubs the assembler expects from the transport ---------------------- */
struct fake_ring {
    uint64_t contended;
    char data[8192];
    size_t used;
    size_t appends;
    size_t last_append;
};
static struct fake_ring usb_log_buffer;
static unsigned int refuse_appends;     /* refuse this many appends first */
static unsigned int full_buffer;        /* refuse without counting contention */

static size_t backlog_write(const void *bytes, size_t count)
{
    if (full_buffer) return 0;
    if (refuse_appends) {
        refuse_appends--;
        __atomic_fetch_add(&usb_log_buffer.contended, count, __ATOMIC_RELAXED);
        return 0;
    }
    if (usb_log_buffer.used + count > sizeof usb_log_buffer.data) return 0;
    memcpy(usb_log_buffer.data + usb_log_buffer.used, bytes, count);
    usb_log_buffer.used += count;
    usb_log_buffer.appends++;
    usb_log_buffer.last_append = count;
    return count;
}

/* ---- the extracted assembler -------------------------------------------- */
#include "mirror_under_test.c"

/* putc hands a finished line to this; the harness keeps the ring as the sink. */
size_t qcom_usb_debug_write(const void *bytes, size_t count)
{
    return mirror_append(bytes, count);
}

/* ---- the extracted putc -------------------------------------------------- */
#include "putc_under_test.c"

/* ---- checks -------------------------------------------------------------- */
static unsigned int failures;

static void check(int ok, const char *what)
{
    printf("%s %s\n", ok ? "ok  " : "FAIL", what);
    if (!ok) failures++;
}

static void reset(void)
{
    memset(&usb_log_buffer, 0, sizeof usb_log_buffer);
    refuse_appends = 0;
    full_buffer = 0;
    mirror_used = 0;
    mirror_lost = 0;
    mirror_retried = 0;
    mirror_owner = 0;
}

static void put(const char *text)
{
    while (*text) qcom_usb_debug_putc(*text++);
}

int main(void)
{
    char longline[601];
    size_t i, total;

    /* 1. A kprintf line is one append, not one per byte. */
    reset();
    put("abc\n");
    check(usb_log_buffer.appends == 1 && usb_log_buffer.used == 4 &&
          memcmp(usb_log_buffer.data, "abc\n", 4) == 0,
          "a whole line reaches the ring in one append");

    /* 2. Nothing leaves the assembler before the newline. */
    reset();
    put("partial");
    check(usb_log_buffer.appends == 0, "an unfinished line is held, not written");
    mirror_line_out("X\n", 2);
    check(usb_log_buffer.appends == 2 &&
          memcmp(usb_log_buffer.data, "partialX\n", 9) == 0,
          "a whole line from another producer publishes the partial first, in order");

    /* 3. A refused append is retried and the bytes still arrive, once. */
    reset();
    refuse_appends = 3;
    put("hi\n");
    check(usb_log_buffer.used == 3 && memcmp(usb_log_buffer.data, "hi\n", 3) == 0,
          "a refused append is retried until the line lands, byte-exact");
    check(mirror_lost == 0 && mirror_retried >= 1,
          "a retried append is counted as a retry, never as a loss");

    /* 4. A refusal that persists is counted, and never duplicated. */
    reset();
    refuse_appends = 1000;
    put("hi\n");
    check(usb_log_buffer.used == 0 && mirror_lost == 3,
          "a persistent refusal counts exactly the bytes it could not place");
    refuse_appends = 0;
    put("yo\n");
    check(usb_log_buffer.used == 3 && memcmp(usb_log_buffer.data, "yo\n", 3) == 0 &&
          mirror_lost == 3,
          "the lost line is not replayed, duplicated or counted twice");

    /* 5. A full ring is overflow, not a mirror loss. */
    reset();
    full_buffer = 1;
    put("full\n");
    check(mirror_lost == 0, "a full buffer is the ring's overflow, not a mirror loss");
    full_buffer = 0;

    /* 6. A line longer than the assembler splits, losing nothing. */
    reset();
    for (i = 0; i < sizeof longline - 1; i++) longline[i] = (char)('a' + (i % 26));
    longline[sizeof longline - 1] = '\n';
    for (i = 0; i < sizeof longline; i++) qcom_usb_debug_putc(longline[i]);
    total = usb_log_buffer.used;
    check(total == sizeof longline && memcmp(usb_log_buffer.data, longline, sizeof longline) == 0,
          "a line longer than the buffer splits at its boundary and loses nothing");
    check(usb_log_buffer.appends >= 2 && usb_log_buffer.last_append <= MIRROR_LINE_BYTES,
          "every append still fits the assembler buffer");

    /* 7. A flush publishes the held line, and is harmless when there is none. */
    reset();
    put("drain");
    mirror_flush();
    check(usb_log_buffer.used == 5 && memcmp(usb_log_buffer.data, "drain", 5) == 0,
          "a flush publishes the held partial line before the transport is drained");
    mirror_flush();
    check(usb_log_buffer.used == 5 && mirror_owner == 0,
          "flushing an empty assembler writes nothing and leaves it free");

    /* 8. Panic entry publishes what is buffered and frees the assembler. */
    reset();
    put("tail");
    mirror_panic_release();
    check(usb_log_buffer.used == 4 && memcmp(usb_log_buffer.data, "tail", 4) == 0,
          "panic entry publishes the partial line instead of dropping it");
    check(mirror_owner == 0, "panic entry leaves the assembler free");

    /* 9. Panic entry does not split a line another CPU is assembling. */
    reset();
    mirror_owner = 1;                 /* pretend another CPU is mid-line */
    mirror_panic_release();
    check(usb_log_buffer.used == 0 && mirror_owner == 0,
          "panic entry waits for a foreign producer instead of splitting its line");

    printf(failures ? "FAIL: %u of the checks above\n" : "PASS: %u console mirror checks\n",
           failures ? failures : 9u);
    return failures ? 1 : 0;
}
