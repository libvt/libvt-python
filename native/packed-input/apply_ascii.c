/* SPDX-License-Identifier: MIT */
#include <stddef.h>
#include <stdint.h>
#include <string.h>

#if !defined(LIBVT_SCALAR) && defined(__aarch64__) && __BYTE_ORDER__ == __ORDER_LITTLE_ENDIAN__
#include <arm_neon.h>
#define LIBVT_NEON 1
#endif

enum {
    column_bytes = 16,
    code_bits = (1u << 21) - 1,
    empty_code = 0x110000,
    written = 1u << 23,
    wrapped = 1,
    modified = 2,
    carriage_return_on_lf = 1,
    keep_phantom_column = 2,
    keep_last_graphic = 4,
    negative_origins = 8,
    retain_rows = 16
};

struct row_metrics {
    size_t used;
    size_t written;
    size_t charge;
};

struct cursor {
    size_t rows;
    size_t cols;
    size_t row;
    size_t col;
    size_t anchor_row;
    size_t anchor_col;
    size_t scrolls;
    size_t capacity;
    uint64_t glyph;
    int last;
    int pending;
    unsigned options;
    size_t base;
};

static void put64(uint8_t *dst, uint64_t value) {
    for (unsigned i = 0; i < 8; ++i)
        dst[i] = (uint8_t)(value >> (8u * i));
}

static void place_ascii(uint8_t *dst, uint8_t ch, uint64_t origin) {
    put64(dst, (ch ^ 32u) | written);
    put64(dst + 8, origin);
}

static size_t printable_prefix(const uint8_t *input, size_t count) {
    size_t used = 0;
#ifdef LIBVT_NEON
    for (; count - used >= 16; used += 16) {
        const uint8x16_t bytes = vld1q_u8(input + used);
        if (vminvq_u8(bytes) < 32 || vmaxvq_u8(bytes) > 126)
            break;
    }
#endif
    while (used < count && input[used] >= 32 && input[used] <= 126)
        ++used;
    return used;
}

static void place_run(uint8_t *dst, const uint8_t *input, size_t count,
                      uint64_t first, int negative) {
    const uint64_t step = negative ? UINT64_MAX : 1;
    uint64_t origin = negative ? 0 - first : first;
    size_t used = 0;
#ifdef LIBVT_NEON
    const uint8x8_t xor_space = vdup_n_u8(32);
    const uint32x4_t written_flag = vdupq_n_u32(written);
    for (; count - used >= 8; used += 8) {
        const uint16x8_t units = vmovl_u8(veor_u8(vld1_u8(input + used), xor_space));
        const uint32x4_t lower = vorrq_u32(vmovl_u16(vget_low_u16(units)), written_flag);
        const uint32x4_t upper = vorrq_u32(vmovl_u16(vget_high_u16(units)), written_flag);
        const uint64x2_t pairs[4] = {
            vmovl_u32(vget_low_u32(lower)), vmovl_u32(vget_high_u32(lower)),
            vmovl_u32(vget_low_u32(upper)), vmovl_u32(vget_high_u32(upper)),
        };
        for (size_t i = 0; i < 4; ++i) {
            const uint64x2_t origins = vsetq_lane_u64(origin + step, vdupq_n_u64(origin), 1);
            const uint8x16x2_t columns = {{
                vreinterpretq_u8_u64(vzip1q_u64(pairs[i], origins)),
                vreinterpretq_u8_u64(vzip2q_u64(pairs[i], origins)),
            }};
            vst1q_u8_x2(dst + column_bytes * (used + 2 * i), columns);
            origin += 2 * step;
        }
    }
#endif
    for (; used < count; ++used, origin += step)
        place_ascii(dst + column_bytes * used, input[used], origin);
}

static uint32_t get32(const uint8_t *p) {
    return (uint32_t)p[0] | (uint32_t)p[1] << 8 |
           (uint32_t)p[2] << 16 | (uint32_t)p[3] << 24;
}

static struct row_metrics measure_row(const uint8_t *data, size_t cols) {
    struct row_metrics metric = { 0, 0, 16 + column_bytes * cols };
    for (size_t i = 0; i < cols; ++i, data += column_bytes) {
        const uint32_t word = get32(data);
        if (word || get32(data + 4))
            metric.used = i + 1;
        if (word & written)
            metric.written = i + 1;
        const uint32_t code = word & code_bits;
        if (code != empty_code) {
            const uint32_t scalar = code ^ 32u;
            metric.charge += 1u + (scalar >= 128) + (scalar >= 2048) + (scalar >= 65536);
        }
    }
    return metric;
}

static size_t slot(const struct cursor *state, size_t row) {
    return (state->base + state->scrolls + row) % state->rows;
}

static int can_advance_line(const struct cursor *state) {
    return state->row + 1 < state->rows ||
           !(state->options & retain_rows) || state->scrolls < state->capacity;
}

static void advance_line(struct cursor *state, uint8_t *viewport, uint8_t *marks,
                         uint8_t *archive, uint8_t *archive_marks, size_t stride) {
    if (state->row + 1 < state->rows) {
        ++state->row;
        return;
    }
    const size_t at = slot(state, 0);
    uint8_t *row = viewport + stride * at;
    if (state->options & retain_rows) {
        memcpy(archive + stride * state->scrolls, row, stride);
        archive_marks[state->scrolls] = marks[at];
    }
    memset(row, 0, stride);
    marks[at] = modified;
    ++state->scrolls;
}

/* Consume a prefix of ordinary text and CR/LF/HT. The caller owns publication. */
size_t libvt_apply_ascii_v3(const uint8_t *input, size_t length, struct cursor *state,
                          uint8_t *viewport, uint8_t *marks, const uint8_t *tabs,
                          uint8_t *archive, uint8_t *archive_marks,
                          struct row_metrics *metrics) {
    if (state->rows == 0 || state->cols == 0 ||
        state->cols > (SIZE_MAX - 16) / (column_bytes + 4) ||
        state->row >= state->rows || state->col >= state->cols ||
        state->base >= state->rows)
        return 0;
    const size_t stride = column_bytes * state->cols;
    if (state->rows > SIZE_MAX / stride || state->capacity > SIZE_MAX / stride ||
        length > SIZE_MAX - 2 * state->rows)
        return 0;

    for (size_t row = 0; row < state->rows; ++row)
        marks[row] &= wrapped;
    size_t at = 0;
    while (at < length) {
        uint8_t ch = input[at];
        if (ch >= 32 && ch <= 126) {
            if (state->pending) {
                if (!can_advance_line(state))
                    break;
                marks[slot(state, state->row)] = modified |
                    (state->col + 1 == state->cols ? wrapped : 0);
                advance_line(state, viewport, marks, archive, archive_marks, stride);
                state->col = 0;
            }
            const size_t index = slot(state, state->row);
            uint8_t *cell = viewport + stride * index + column_bytes * state->col;
#ifdef LIBVT_SCALAR
            const size_t count = printable_prefix(input + at, 1);
#else
            const size_t room = state->cols - state->col;
            const size_t count = printable_prefix(input + at, room < length - at ? room : length - at);
#endif
            place_run(cell, input + at, count, state->glyph + 1,
                      state->options & negative_origins);
            state->glyph += count;
            marks[index] |= modified;
            state->anchor_row = state->row;
            state->col += count - 1;
            state->anchor_col = state->col;
            state->last = input[at + count - 1];
            state->pending = state->col + 1 == state->cols;
            if (!state->pending)
                ++state->col;
            at += count;
            continue;
        }
        if (ch == 10) {
            if (!can_advance_line(state))
                break;
            advance_line(state, viewport, marks, archive, archive_marks, stride);
            const int cr = (state->options & carriage_return_on_lf) != 0;
            state->pending = state->pending && !cr &&
                             (state->options & keep_phantom_column);
            if (cr)
                state->col = 0;
        } else if (ch == 13) {
            state->col = 0;
            state->pending = 0;
        } else if (ch == 9) {
            if (state->col + 1 < state->cols)
                ++state->col;
            while (state->col + 1 < state->cols && !tabs[state->col])
                ++state->col;
        } else {
            break;
        }
        state->anchor_row = state->rows;
        if (!(state->options & keep_last_graphic))
            state->last = 0;
        ++at;
    }
    if (at && metrics) {
        for (size_t row = 0; row < state->rows; ++row) {
            if (marks[row] & modified)
                metrics[row] = measure_row(viewport + row * stride, state->cols);
        }
    }
    return at;
}
