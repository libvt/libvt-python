/* SPDX-License-Identifier: MIT
 *
 * libvt packed engine. See vtengine.h for scope, layout and threading.
 *
 * Ownership. The engine owns the working viewport. A publication is an immutable snapshot:
 * an array of reference-counted row handles plus the cursor, an exact byte charge and the style
 * table its pens index. Two strategies produce the same snapshots:
 *   COW   the viewport shares row blocks with snapshots; the first write after a seal copies a
 *         shared block, so a snapshot never changes.
 *   COPY  the viewport rows are private; a seal copies only the rows written since the previous
 *         seal and snapshots reference those frozen copies.
 *
 * Parsing. Ground text and C0 controls apply in place. An ESC opens a sequence whose raw bytes the
 * engine keeps until the sequence ends, so a sequence that crosses reads continues natively and the
 * host can replay exactly those bytes through its own parser when it takes the state back. A
 * sequence the engine does not own is never half applied: the call stops at the ESC (or, for a
 * sequence begun in an earlier call, at the start of this call's input) and the host parses on.
 */
#include "vtengine.h"

#include <stdlib.h>
#include <string.h>

#if !defined(__BYTE_ORDER__) || __BYTE_ORDER__ != __ORDER_LITTLE_ENDIAN__
#define VTP_BIG_ENDIAN 1
#endif

/* Reference counts and process-wide counters are atomic unless the host says it serializes every
 * call into this library (an interpreter whose global lock is held around each one). */
static int g_atomic = 1;
void vtp_set_atomic(int on) { g_atomic = on != 0; }
#define FAA(p, n) \
    (__builtin_expect(g_atomic, 1) ? __atomic_fetch_add((p), (n), __ATOMIC_ACQ_REL) \
                                   : ((*(p) += (n)) - (n)))
#define FAS(p, n) \
    (__builtin_expect(g_atomic, 1) ? __atomic_fetch_sub((p), (n), __ATOMIC_ACQ_REL) \
                                   : ((*(p) -= (n)) + (n)))
#define ATOMIC_ADD(p, n) FAA((p), (n))
#define ATOMIC_LOAD(p) (__builtin_expect(g_atomic, 1) ? __atomic_load_n((p), __ATOMIC_ACQUIRE) : *(p))

/* Bump an engine counter and its process-wide total. */
#define BUMP(e, field, n) ((e)->c.field += (n), (void)FAA(&g_counters.field, (n)))
#define BUMP_AT(e, field, i, n) ((e)->c.field[i] += (n), (void)FAA(&g_counters.field[i], (n)))

#define WRITTEN (1u << 23)
#define PROTECTED (1u << 24)
#define EXTRA (1u << 25) /* the cell's whole text is in the row's multi-scalar table */
#define CODE_MASK 0x7fu
#define CODE21 0x1fffffu
#define EMPTY_CODE 0x110000u /* an empty text: continuation and spacer cells */
#define ROLE_SHIFT 21

#define COLOR(kind, value) (((uint32_t)(kind) << 24) | (uint32_t)(value))
#define ATTR_UNDERLINE 7u
#define ATTR_BOLD (1u << 8)
#define ATTR_DIM (1u << 9)
#define ATTR_ITALIC (1u << 10)
#define ATTR_BLINK (1u << 11)
#define ATTR_REVERSE (1u << 12)
#define ATTR_CONCEAL (1u << 13)
#define ATTR_STRIKE (1u << 14)
#define ATTR_OVERLINE (1u << 15)

/* A CSI the engine keeps natively holds at most this many bytes after "ESC [". */
#define CSI_MAX 62u
#define MAX_VALUES 40u

struct vtp_row {
    uint32_t refs;
    uint32_t occ; /* initialised cells; the rest read as zero */
    uint64_t epoch;
    uint64_t identity;
    uint32_t wrapped;
    uint32_t cap; /* capacity in cells */
    void *aux;
    void *aux2;          /* the host's archived (compressed) form of an archived row */
    struct vtp_ext *ext; /* multi-scalar cells, or NULL */
    uint32_t charge;     /* cached host charge of a VTP_ROW_UNI row, zero when unknown */
    uint32_t flags;      /* VTP_ROW_UNI, VTP_ROW_WIDE */
    uint32_t nruns;      /* compact rows (cap == 0): pen and origin runs at the start of cells */
    uint32_t pad_;
    uint8_t cells[];     /* full row: cap cells of 16 bytes. Compact row: nruns runs, then occ ASCII bytes */
};

/* A compact archived row holds written ASCII cells only. A run is a stretch of cells with one pen
 * whose origins count up by one from the run's first. The row stays immutable and shared like a
 * full row; readers expand it into the 16-byte cell layout. */
struct vtp_crun {
    uint32_t start, pen;
    int64_t origin;
};
#define CRUN_MAX 16u
#define CRUN_GAP 0x80000000u /* in a run's pen: cells with no text and no origin */

/* An OSC 8 hyperlink: a reference-counted record that holds the host's Hyperlink object (retained
 * through the aux callbacks) and the UTF-8 of its uri and id. Rows, the engine's pen and its saved
 * slot share records by reference, so a record lives exactly as long as a cell or slot names it.
 * The host's charge counts a link's bytes once per run of adjacent cells that hold the same
 * object, so identity is the object; equality of pictures is by value (uri and id). */
struct vtp_link {
    uint32_t refs;
    uint32_t uri_len, id_len;
    uint32_t has_id;
    void *obj;
    uint8_t bytes[]; /* uri, then id */
};

/* The host's Cell for an extent, in a box every copy of the row shares: Python makes the Cell once, when it
 * writes the cell, and every row derived from that one keeps the very object, so a Cell the host builds
 * lazily for any copy must reach all of them (a checkpoint writes shared objects once). */
struct vtp_cellbox {
    uint32_t refs;
    void *obj; /* the host's Cell, or NULL until the host builds one */
};

struct vtp_extent {
    uint32_t col, len;
    struct vtp_cellbox *box; /* the host's Cell for this entry, shared by every copy of the row */
    struct vtp_link *link; /* the cell's hyperlink, or NULL */
    uint8_t text[VTP_EXT_TEXT];
};

struct vtp_ext {
    uint32_t n, cap;
    struct vtp_extent ents[];
};

struct vtp_styles {
    uint32_t refs;
    uint32_t count;
    uint32_t cap; /* styles this table may hold: the capacity, or the host's smaller limit */
    vtp_style *chunk[VTP_STYLE_CHUNKS];
    void **aux[VTP_STYLE_CHUNKS];
    uint32_t *index; /* open addressing, id + 1, zero is empty; touched by the owning engine only */
    uint32_t index_cap;
};

/* The archive is a deque of chunks. A chunk is append-only: entries below n never change, except
 * that the last archived row can be replaced in a private copy of its chunk. A view lists the chunks
 * a publication saw and how much of each, so rows the engine evicted later stay readable. */
struct vtp_hchunk {
    uint32_t refs;
    uint32_t n;
    vtp_styles *styles; /* the table the pens of these rows index */
    vtp_row *rows[VTP_HCHUNK];
};
typedef struct vtp_hchunk vtp_hchunk;

struct vtp_hspan {
    vtp_hchunk *chunk;
    uint32_t start, stop;
};

struct vtp_hview {
    uint32_t refs;
    uint32_t nspans;
    uint64_t count, bytes;
    void *aux; /* the host's tuple of rows, shared by every publication of this archive */
    struct vtp_hspan spans[];
};

struct vtp_snap {
    uint32_t refs;
    uint32_t nrows;
    uint64_t serial;
    uint64_t charge;
    uint64_t scrolled;
    uint32_t y, x, pending;
    vtp_styles *styles;
    vtp_hview *hv;
    vtp_row *rows[];
};

enum { SQ_NONE = 0, SQ_ESC, SQ_CSI, SQ_OSC, SQ_DCSH, SQ_DCS, SQ_APC, SQ_U8 };
enum { CLS_UNDECIDED = 0, CLS_SKIP, CLS_TITLE };
enum { RUN_DONE = 0, RUN_MORE, RUN_HANDBACK, RUN_TOKEN };

struct vtp_seq {
    uint32_t kind;
    uint32_t cls;
    uint8_t *buf;
    size_t len, cap;
    size_t head;     /* bytes of introducer and header; the payload starts here */
    size_t pre_len;  /* bytes kept from earlier calls */
    size_t begin;    /* offset in the current call where the sequence began */
    size_t stored;   /* payload bytes counted against the budget */
    int32_t code;    /* OSC selector once decided */
    size_t value_at; /* buf offset of the OSC value (after the first ';') */
    uint8_t from_prev;
    uint8_t esc;     /* ESC seen inside a string, waiting for the next byte */
    int64_t saved_start; /* last_start before this sequence began, restored on a hand back */
};

struct vtp_engine {
    uint32_t rows, cols, options, strategy;
    uint64_t meta_charge, row_charge;
    vtp_row **view;
    vtp_row **sealed;
    uint8_t *dirty;
    uint8_t *tabs;
    uint32_t base;
    uint32_t top, bottom; /* DECSTBM region, inclusive; the full height by default */
    uint32_t y, x, pending, anchor_row, anchor_col;
    int32_t last;
    uint64_t glyph, sequence, scrolled;
    uint64_t epoch;
    int changed;
    int meta_dirty;
    uint32_t py, px, ppending;
    uint64_t pscrolled;
    uint64_t serial;
    uint64_t digest;
    uint64_t ledger[VTP_LEDGER];
    vtp_snap *latest;
    vtp_styles *styles;
    uint32_t pen, pen_bg;
    vtp_limits limits;
    struct vtp_seq seq;
    uint32_t tok_code, tok_term;
    size_t tok_at, tok_len;
    uint32_t stop;
    uint32_t loaded;
    uint32_t failed;
    uint64_t stream_pos;  /* bytes consumed since load: the call base for offsets */
    int64_t last_start;   /* stream offset of the last ESC consumed, or -1 */
    uint32_t touched;     /* bit 0: Grid.leading would have been assigned */
    int sv_valid;         /* a saved cursor the engine can restore (DECSC state, one slot) */
    int sv_native;        /* ... and the engine itself saved it since load: the host adopts it */
    int sv_touched;       /* Grid.leading was already assigned when the engine first saved */
    int sv_scrolled;      /* Grid.scrolled_total was already assigned when the engine first saved */
    int scr_seen;         /* Grid.scrolled_total was assigned since load */
    int scr_touched;      /* ... and Grid.leading had been assigned before that */
    uint32_t sv_y, sv_x, sv_pending;
    int sv_wrap;          /* autowrap when saved */
    int sv_protect;       /* DECSCA state when saved */
    int sv_origin;        /* origin mode when saved */
    vtp_style sv_style;
    struct vtp_link *link;    /* the current hyperlink: written into every cell */
    struct vtp_link *sv_link; /* ... and the one the saved slot holds */
    int erase_ed;         /* the erase in progress is ED, not EL */
    int erase_sel;        /* the erase in progress is DECSED or DECSEL: protected cells stay */
    int uni_seen;         /* some viewport row carries a non-ASCII charge */
    int wide_seen;        /* some row holds a wide, continuation, spacer or multi-scalar cell */
    int hist_wide;        /* an archived row holds a wide, continuation, spacer or multi-scalar cell */
    int erase_dry;        /* an erase is only being checked for cells Python repairs */
    int erase_hit;
    uint8_t last_u8[VTP_EXT_TEXT];
    uint32_t last_len;
    uint8_t lead[VTP_EXT_TEXT]; /* Grid.leading: a prepend (or several) held for the next scalar */
    uint32_t lead_len;
    /* history ring */
    vtp_hchunk **hc;
    uint32_t hc_head, hc_len, hc_cap;
    uint32_t hfirst;      /* index of the oldest live row in the first chunk */
    uint64_t hcount, hbytes, hgen, phgen;
    vtp_hview *hview;     /* cached view of generation hview_gen */
    uint64_t hview_gen;
    vtp_row *spare[VTP_SPARE];
    uint32_t nspare;
    int retained;         /* the host held the previous publication when the latest one was sealed */
    int hold;             /* synchronized output: nothing seals until the host releases it */
    int own_sync;         /* private mode 2026 is the host's token, not a hand back */
    uint8_t own[264];     /* bitmap of the private modes handed to the host as tokens, then ANSI modes at VTP_OWN_ANSI + n */
    vtp_counters c;
};

static void (*aux_release)(void *);
static void (*aux_retain)(void *);
static void *(*aux_share)(vtp_row *);
/* Row blocks and snapshots can outlive their engine (a held frame), so live bytes are process-wide. */
static uint64_t g_live_bytes, g_peak_live_bytes, g_links_live;
static vtp_counters g_counters;

uint32_t vtp_abi_version(void) { return VTP_ABI_VERSION; }
void vtp_set_aux_release(void (*release)(void *)) {
    __atomic_store_n(&aux_release, release, __ATOMIC_RELEASE);
}
void vtp_set_aux_retain(void (*retain)(void *)) {
    __atomic_store_n(&aux_retain, retain, __ATOMIC_RELEASE);
}
void vtp_set_aux_share(void *(*share)(vtp_row *)) {
    __atomic_store_n(&aux_share, share, __ATOMIC_RELEASE);
}

/* ---- memory --------------------------------------------------------------------------- */

static inline size_t row_bytes(uint32_t cap) { return sizeof(vtp_row) + (size_t)cap * VTP_COLUMN; }
static inline size_t crow_bytes(uint32_t nruns, uint32_t occ) {
    return sizeof(vtp_row) + (size_t)nruns * sizeof(struct vtp_crun) + occ;
}
static inline size_t row_alloc_bytes(const vtp_row *r) {
    return r->cap ? row_bytes(r->cap) : crow_bytes(r->nruns, r->occ);
}

static void live_add(size_t n) {
    const uint64_t now = FAA(&g_live_bytes, (uint64_t)n) + n;
    if (!__builtin_expect(g_atomic, 1)) {
        if (now > g_peak_live_bytes)
            g_peak_live_bytes = now;
        return;
    }
    uint64_t peak = __atomic_load_n(&g_peak_live_bytes, __ATOMIC_RELAXED);
    while (now > peak &&
           !__atomic_compare_exchange_n(&g_peak_live_bytes, &peak, now, 1, __ATOMIC_RELAXED,
                                        __ATOMIC_RELAXED))
        ;
}

static void live_sub(size_t n) { (void)FAS(&g_live_bytes, (uint64_t)n); }

static vtp_row *row_new(vtp_engine *e, uint32_t cap) {
    vtp_row *r = malloc(row_bytes(cap));
    if (r == NULL)
        return NULL;
    r->refs = 1;
    r->occ = 0;
    r->epoch = 0;
    r->identity = 0;
    r->wrapped = 0;
    r->cap = cap;
    r->aux = NULL;
    r->aux2 = NULL;
    r->ext = NULL;
    r->charge = 0;
    r->flags = 0;
    r->nruns = 0;
    BUMP(e, allocations, 1);
    live_add(row_bytes(cap));
    return r;
}

static struct vtp_cellbox *cellbox_new(void) {
    struct vtp_cellbox *b = calloc(1, sizeof *b);
    if (b != NULL)
        b->refs = 1;
    return b;
}

static void cellbox_unref(struct vtp_cellbox *b) {
    if (b == NULL || FAS(&b->refs, 1u) != 1)
        return;
    if (b->obj != NULL && aux_release != NULL)
        aux_release(b->obj);
    free(b);
}

static void ext_drop_cell(struct vtp_extent *x) {
    cellbox_unref(x->box);
    x->box = NULL;
}

static inline uint64_t link_bytes(const struct vtp_link *l) {
    return sizeof *l + l->uri_len + l->id_len;
}

static struct vtp_link *link_ref(struct vtp_link *l) {
    if (l != NULL)
        (void)FAA(&l->refs, 1u);
    return l;
}

static void link_unref(struct vtp_link *l) {
    if (l == NULL || FAS(&l->refs, 1u) != 1)
        return;
    if (l->obj != NULL && aux_release != NULL)
        aux_release(l->obj);
    live_sub(link_bytes(l));
    (void)FAS(&g_links_live, 1u);
    free(l);
}

/* A record for the host's link, holding its own reference to the object; NULL for no link or when
 * memory is short (the caller checks the descriptor). */
static struct vtp_link *link_new(vtp_engine *e, const vtp_link_desc *d) {
    if (d == NULL || d->object == NULL || d->uri == NULL)
        return NULL;
    struct vtp_link *l = malloc(sizeof *l + (size_t)d->uri_len + d->id_len);
    if (l == NULL)
        return NULL;
    l->refs = 1;
    l->uri_len = d->uri_len;
    l->id_len = d->id != NULL ? d->id_len : 0;
    l->has_id = d->id != NULL;
    l->obj = d->object;
    memcpy(l->bytes, d->uri, d->uri_len);
    if (l->id_len)
        memcpy(l->bytes + d->uri_len, d->id, l->id_len);
    if (aux_retain != NULL)
        aux_retain(l->obj);
    live_add(link_bytes(l));
    (void)FAA(&g_links_live, 1u);
    BUMP(e, links, 1);
    return l;
}

/* Equal as Hyperlink values: the same object, or the same uri and the same id (None is not ""). */
static int link_equal(const struct vtp_link *a, const struct vtp_link *b) {
    if (a == b)
        return 1;
    if (a == NULL || b == NULL)
        return 0;
    return a->obj == b->obj ||
           (a->uri_len == b->uri_len && a->id_len == b->id_len && a->has_id == b->has_id &&
            memcmp(a->bytes, b->bytes, (size_t)a->uri_len + a->id_len) == 0);
}

/* Release what an entry holds: its host Cell and its link. */
static void ext_release(struct vtp_extent *x) {
    ext_drop_cell(x);
    link_unref(x->link);
    x->link = NULL;
}

static void ext_free(vtp_row *r) {
    if (r->ext != NULL)
        for (uint32_t i = 0; i < r->ext->n; i++)
            ext_release(&r->ext->ents[i]);
    free(r->ext);
    r->ext = NULL;
}

static void row_free(vtp_row *r) {
    ext_free(r);
    void *aux = r->aux;
    if (aux != NULL && aux_release != NULL)
        aux_release(aux);
    if (r->aux2 != NULL && aux_release != NULL)
        aux_release(r->aux2);
    live_sub(row_alloc_bytes(r));
    free(r);
}

static inline void row_unref(vtp_row *r) {
    if (FAS(&r->refs, 1u) == 1)
        row_free(r);
}

static inline void row_ref(vtp_row *r) { ATOMIC_ADD(&r->refs, 1u); }
static inline uint32_t row_refs(const vtp_row *r) { return ATOMIC_LOAD(&r->refs); }

static void aux_clear(vtp_row *r) {
    if (r->aux2 != NULL) {
        if (aux_release != NULL)
            aux_release(r->aux2);
        r->aux2 = NULL;
    }
    if (r->aux != NULL) {
        if (aux_release != NULL)
            aux_release(r->aux);
        r->aux = NULL;
    }
}


/* ---- Unicode ---------------------------------------------------------------------------- */

/* libvt's own property tables, installed by the host from libvt.unicode: a two-stage array of
 * 16-bit words. Bits 0-1 width, 2-5 grapheme break class, 6-7 InCB, 8 ExtPict, 10 VS base, 12
 * East Asian ambiguous. The engine never carries tables of its own. */
typedef struct {
    uint32_t block_count;
    uint16_t index[0x1100];
    uint16_t blocks[];
} unicode_tables;

/* A process installs one immutable pair. Concurrent admissions must compare with the
 * same pair that readers see, even when the first two calls overlap. */
static const unicode_tables *g_unicode;

int vtp_unicode_set(const uint16_t *index, uint32_t index_count, const uint16_t *blocks,
                    uint32_t block_count) {
    if (index == NULL || blocks == NULL || index_count != 0x1100u || block_count % 256u != 0)
        return -1;
    for (uint32_t i = 0; i < index_count; i++)
        if ((uint32_t)(index[i] + 1u) * 256u > block_count)
            return -1;
    const size_t bytes = (size_t)block_count * sizeof(*blocks);
    const unicode_tables *have = __atomic_load_n(&g_unicode, __ATOMIC_ACQUIRE);
    if (have == NULL) {
        unicode_tables *made = malloc(sizeof(*made) + bytes);
        if (made == NULL)
            return -1;
        made->block_count = block_count;
        memcpy(made->index, index, sizeof(made->index));
        memcpy(made->blocks, blocks, bytes);
        if (__atomic_compare_exchange_n(&g_unicode, &have, made, 0, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE))
            return 0;
        free(made);
    }
    return have->block_count == block_count && memcmp(have->index, index, sizeof(have->index)) == 0 &&
                   memcmp(have->blocks, blocks, bytes) == 0
               ? 0
               : -1;
}

static inline int uni_ready(void) { return __atomic_load_n(&g_unicode, __ATOMIC_ACQUIRE) != NULL; }
static inline uint32_t uprop(uint32_t cp) {
    const unicode_tables *tables = __atomic_load_n(&g_unicode, __ATOMIC_ACQUIRE);
    return tables->blocks[((uint32_t)tables->index[cp >> 8] << 8) + (cp & 255u)];
}
static inline uint32_t ugcb(uint32_t cp) { return (uprop(cp) >> 2) & 15u; }

static inline uint32_t ucolumns(uint32_t prop, uint32_t uni) {
    const uint32_t native = prop & 3u;
    if (native == 1 && (prop & 4096u))
        return (uni & VTP_UNI_AMBIGUOUS_WIDE) ? 2u : 1u;
    return native;
}

/* libvt.unicode.joins: whether scalar c continues the cluster cl[0..n). */
static int uni_joins(const uint32_t *cl, uint32_t n, uint32_t c, int enabled) {
    if (n == 0)
        return 0;
    const uint32_t left = uprop(cl[n - 1]), right = uprop(c);
    const uint32_t a = (left >> 2) & 15u, b = (right >> 2) & 15u;
    if (!enabled)
        return b == 4;
    if (a == 1 && b == 2)
        return 1;
    if (a == 1 || a == 2 || a == 3 || b == 1 || b == 2 || b == 3)
        return 0;
    if ((a == 9 && (b == 9 || b == 10 || b == 12 || b == 13)) ||
        ((a == 10 || a == 12) && (b == 10 || b == 11)) || ((a == 11 || a == 13) && b == 11))
        return 1;
    if (b == 4 || b == 5 || b == 8 || a == 7)
        return 1;
    if (((right >> 6) & 3u) == 2) {
        int linker = 0;
        for (uint32_t i = n; i-- > 0;) {
            const uint32_t incb = (uprop(cl[i]) >> 6) & 3u;
            if (incb == 2)
                return linker;
            if (incb != 1 && incb != 3)
                break;
            linker |= incb == 1;
        }
    }
    if (a == 5 && (right & 256u)) {
        for (uint32_t i = n - 1; i-- > 0;) {
            const uint32_t p = uprop(cl[i]);
            if (((p >> 2) & 15u) != 4)
                return (p & 256u) != 0;
        }
    }
    if (a == 6 && b == 6) {
        uint32_t count = 0;
        for (uint32_t i = n; i-- > 0;) {
            if (((uprop(cl[i]) >> 2) & 15u) != 6)
                break;
            count++;
        }
        return (count % 2u) != 0;
    }
    return 0;
}

/* libvt.unicode.width: the display columns of the cluster cl[0..n). */
static uint32_t uni_width(const uint32_t *cl, uint32_t n, uint32_t uni) {
    if (n == 0)
        return 0;
    uint32_t previous = uprop(cl[0]);
    uint32_t span = ucolumns(previous, uni);
    int single_base = span != 0;
    for (uint32_t i = 1; i < n; i++) {
        const uint32_t ch = cl[i];
        const uint32_t current = uprop(ch);
        const uint32_t columns = ucolumns(current, uni);
        if (ch == 0xfe0eu && (uni & VTP_UNI_VS15_NARROWS) && single_base && (previous & 1024u)) {
            span = 1;
        } else if ((ch == 0xfe0fu && (uni & VTP_UNI_VS16_WIDENS) &&
                    ((previous & 1024u) || (span && (uni & VTP_UNI_VS16_ALWAYS)))) ||
                   (span && (columns || ((current >> 2) & 15u) == 8))) {
            span = 2;
        } else if (!span && columns) {
            span = columns;
            previous = current;
            single_base = 1;
            continue;
        }
        previous = current;
        single_base = 0;
    }
    return span;
}

static inline uint32_t utf8_len(uint32_t cp) { return cp < 0x80 ? 1u : cp < 0x800 ? 2u : cp < 0x10000 ? 3u : 4u; }

static uint32_t utf8_put(uint8_t *out, uint32_t cp) {
    if (cp < 0x80) {
        out[0] = (uint8_t)cp;
        return 1;
    }
    if (cp < 0x800) {
        out[0] = (uint8_t)(0xc0 | (cp >> 6));
        out[1] = (uint8_t)(0x80 | (cp & 0x3f));
        return 2;
    }
    if (cp < 0x10000) {
        out[0] = (uint8_t)(0xe0 | (cp >> 12));
        out[1] = (uint8_t)(0x80 | ((cp >> 6) & 0x3f));
        out[2] = (uint8_t)(0x80 | (cp & 0x3f));
        return 3;
    }
    out[0] = (uint8_t)(0xf0 | (cp >> 18));
    out[1] = (uint8_t)(0x80 | ((cp >> 12) & 0x3f));
    out[2] = (uint8_t)(0x80 | ((cp >> 6) & 0x3f));
    out[3] = (uint8_t)(0x80 | (cp & 0x3f));
    return 4;
}

/* Decode one well-formed scalar: its length, 0 for a valid prefix that needs more bytes, -1 when
 * the bytes are not UTF-8 (the host's decoder then decides what they mean). */
static int utf8_scan(const uint8_t *p, size_t avail, uint32_t *cp) {
    const uint8_t c = p[0];
    if (c < 0xc2 || c > 0xf4)
        return -1;
    const size_t need = c < 0xe0 ? 2 : c < 0xf0 ? 3 : 4;
    uint8_t lo = 0x80, hi = 0xbf;
    if (c == 0xe0)
        lo = 0xa0;
    else if (c == 0xed)
        hi = 0x9f;
    else if (c == 0xf0)
        lo = 0x90;
    else if (c == 0xf4)
        hi = 0x8f;
    uint32_t v = need == 2 ? c & 0x1fu : need == 3 ? c & 0x0fu : c & 0x07u;
    for (size_t i = 1; i < need; i++) {
        if (i >= avail)
            return 0;
        const uint8_t b = p[i];
        if (i == 1 ? (b < lo || b > hi) : (b < 0x80 || b > 0xbf))
            return -1;
        v = (v << 6) | (b & 0x3fu);
    }
    *cp = v;
    return (int)need;
}

/* ---- multi-scalar cells and row charges ------------------------------------------------- */

static inline uint32_t cell_word(const vtp_row *r, uint32_t col) {
    uint32_t w = 0;
    /* A compact archived row keeps runs and ASCII, not 16-byte cells: every role in it is normal. */
    if (r->cap != 0 && col < r->occ)
        memcpy(&w, r->cells + (size_t)col * VTP_COLUMN, 4);
    return w;
}

static inline uint32_t cell_role(const vtp_row *r, uint32_t col) {
    return (cell_word(r, col) >> ROLE_SHIFT) & 3u;
}

/* The table is kept in column order: the first entry whose column is not below col. */
static uint32_t ext_lower(const struct vtp_ext *x, uint32_t col) {
    uint32_t lo = 0, hi = x->n;
    while (lo < hi) {
        const uint32_t mid = lo + (hi - lo) / 2;
        if (x->ents[mid].col < col)
            lo = mid + 1;
        else
            hi = mid;
    }
    return lo;
}

static const struct vtp_extent *ext_find(const vtp_row *r, uint32_t col) {
    if (r->ext == NULL)
        return NULL;
    const uint32_t at = ext_lower(r->ext, col);
    return at < r->ext->n && r->ext->ents[at].col == col ? &r->ext->ents[at] : NULL;
}

static void ext_clear(vtp_row *r, uint32_t lo, uint32_t hi) {
    struct vtp_ext *x = r->ext;
    if (x == NULL)
        return;
    uint32_t keep = 0;
    for (uint32_t i = 0; i < x->n; i++)
        if (x->ents[i].col < lo || x->ents[i].col >= hi) {
            if (keep != i)
                x->ents[keep] = x->ents[i];
            keep++;
        } else {
            ext_release(&x->ents[i]);
        }
    x->n = keep;
    if (keep == 0)
        ext_free(r);
}

static int ext_set(vtp_row *r, uint32_t col, const uint8_t *text, uint32_t len) {
    struct vtp_cellbox *box = cellbox_new();
    if (box == NULL)
        return -1;
    struct vtp_extent *at = (struct vtp_extent *)ext_find(r, col);
    if (at == NULL) {
        if (r->ext == NULL || r->ext->n == r->ext->cap) {
            const uint32_t cap = r->ext == NULL ? 4u : r->ext->cap * 2u;
            struct vtp_ext *grown = realloc(r->ext, sizeof *grown + sizeof(struct vtp_extent) * cap);
            if (grown == NULL) {
                free(box);
                return -1;
            }
            if (r->ext == NULL)
                grown->n = 0;
            grown->cap = cap;
            r->ext = grown;
        }
        const uint32_t pos = ext_lower(r->ext, col);
        if (pos < r->ext->n)
            memmove(&r->ext->ents[pos + 1], &r->ext->ents[pos],
                    sizeof(struct vtp_extent) * (r->ext->n - pos));
        at = &r->ext->ents[pos];
        r->ext->n++;
        at->col = col;
        at->box = NULL;
        at->link = NULL;
    }
    ext_drop_cell(at); /* a new text invalidates the host's Cell; the link stays with the cell */
    at->box = box;
    at->len = len;
    memcpy(at->text, text, len);
    return 0;
}

/* A cell of the row that the host keeps in its extras: text of len bytes and a link, which the
 * entry takes its own reference to. */
static int ext_put(vtp_row *r, uint32_t col, const uint8_t *text, uint32_t len, struct vtp_link *link) {
    if (ext_set(r, col, text, len) < 0)
        return -1;
    struct vtp_extent *at = (struct vtp_extent *)ext_find(r, col);
    if (at->link != link) {
        link_unref(at->link);
        at->link = link_ref(link);
    }
    return 0;
}

static struct vtp_ext *ext_clone(const struct vtp_ext *x) {
    if (x == NULL)
        return NULL;
    struct vtp_ext *c = malloc(sizeof *c + sizeof(struct vtp_extent) * x->cap);
    if (c != NULL) {
        memcpy(c, x, sizeof *c + sizeof(struct vtp_extent) * x->n);
        for (uint32_t i = 0; i < x->n; i++) {
            if (x->ents[i].box != NULL)
                ATOMIC_ADD(&x->ents[i].box->refs, 1u);
            (void)link_ref(x->ents[i].link);
        }
    }
    return c;
}

/* The bytes the host charges a row: 16 + 16 per column plus the UTF-8 of every cell's text. */
static uint64_t row_scan(const vtp_row *r, uint32_t cols) {
    uint64_t total = 16u + 16ull * cols + (cols - r->occ);
    if (r->cap == 0)
        return total + r->occ; /* compact rows hold written ASCII only: one byte per cell */
    /* A link's bytes are charged where a run of cells holding one link object begins. */
    const struct vtp_link *previous = NULL;
    for (uint32_t i = 0; i < r->occ; i++) {
        uint32_t word;
        memcpy(&word, r->cells + (size_t)i * VTP_COLUMN, 4);
        if (word & EXTRA) {
            const struct vtp_extent *x = ext_find(r, i);
            total += x != NULL ? x->len : 0;
            const struct vtp_link *link = x != NULL ? x->link : NULL;
            if (link != NULL && (previous == NULL || previous->obj != link->obj))
                total += (uint64_t)link->uri_len + link->id_len;
            previous = link;
        } else {
            const uint32_t code = word & CODE21;
            if (code != EMPTY_CODE)
                total += utf8_len(code ^ 32u);
            previous = NULL;
        }
    }
    return total;
}

static inline uint64_t row_cost(const vtp_engine *e, vtp_row *r) {
    if (!(r->flags & VTP_ROW_UNI))
        return e->row_charge;
    if (!r->charge)
        r->charge = (uint32_t)row_scan(r, e->cols);
    return r->charge;
}

/* ---- compact archived rows -------------------------------------------------------------- */

/* Expand the occupied cells of a row into out (occ * 16 bytes): a copy for a full row. */
static void row_expand(const vtp_row *r, uint8_t *out) {
    if (r->cap) {
        memcpy(out, r->cells, (size_t)r->occ * VTP_COLUMN);
        return;
    }
    const struct vtp_crun *runs = (const struct vtp_crun *)(const void *)r->cells;
    const uint8_t *txt = r->cells + (size_t)r->nruns * sizeof(struct vtp_crun);
    for (uint32_t k = 0; k < r->nruns; k++) {
        const uint32_t stop = k + 1 < r->nruns ? runs[k + 1].start : r->occ;
        const uint32_t pen = runs[k].pen & ~CRUN_GAP;
        uint8_t *dst = out + (size_t)runs[k].start * VTP_COLUMN;
        if (runs[k].pen & CRUN_GAP) {
            /* Cells the cursor skipped (a tab, a gap) or that an erase left: no text, no origin. */
            for (uint32_t i = runs[k].start; i < stop; i++, dst += VTP_COLUMN) {
                memset(dst, 0, VTP_COLUMN);
                memcpy(dst + 4, &pen, 4);
            }
            continue;
        }
        int64_t origin = runs[k].origin;
        for (uint32_t i = runs[k].start; i < stop; i++, dst += VTP_COLUMN, origin++) {
            const int64_t shown = origin;
            const uint32_t word = (uint32_t)(txt[i] ^ 32u) | WRITTEN;
            memcpy(dst, &word, 4);
            memcpy(dst + 4, &pen, 4);
            memcpy(dst + 8, &shown, 8);
        }
    }
}

/* A compact copy of a full row whose cells are written ASCII or gaps (a zero word and origin, with
 * any pen) in at most CRUN_MAX runs, or NULL. The caller keeps the original. A row with a
 * multi-scalar cell, a flag or another origin pattern stays a full block. */
static vtp_row *row_compact(vtp_engine *e, const vtp_row *r) {
    const uint32_t occ = r->occ;
    if (r->cap == 0 || r->ext != NULL || r->flags != 0 || occ > 4096u) return NULL;
    uint8_t txt[4096];
    struct vtp_crun runs[CRUN_MAX];
    uint32_t n = 0;
    uint32_t pen_prev = 0, kind_prev = 0;
    int64_t origin_prev = 0;
    for (uint32_t i = 0; i < occ; i++) {
        const uint8_t *cell = r->cells + (size_t)i * VTP_COLUMN;
        uint32_t word, pen;
        int64_t origin;
        memcpy(&word, cell, 4);
        memcpy(&pen, cell + 4, 4);
        memcpy(&origin, cell + 8, 8);
        uint32_t kind;
        if (word == 0) {
            if (origin != 0) return NULL;
            kind = CRUN_GAP;
            txt[i] = ' ';
        } else {
            if ((word & ~0xffu) != WRITTEN || (word & 0xffu) >= 0x80u) return NULL;
            kind = 0;
            txt[i] = (uint8_t)((word & 0xffu) ^ 32u);
        }
        if (pen & CRUN_GAP)
            return NULL;
        if (i == 0 || kind != kind_prev || pen != pen_prev || (kind == 0 && origin != origin_prev + 1)) {
            if (n == CRUN_MAX) return NULL;
            runs[n++] = (struct vtp_crun){i, pen | kind, origin};
        }
        kind_prev = kind;
        pen_prev = pen;
        origin_prev = origin;
    }
    const size_t bytes = crow_bytes(n, occ);
    vtp_row *c = malloc(bytes);
    if (c == NULL)
        return NULL;
    c->refs = 1;
    c->occ = occ;
    c->epoch = 0;
    c->identity = r->identity;
    c->wrapped = r->wrapped;
    c->cap = 0;
    /* The copy is the same row to the host: it shares the host's row cache (made now if the row has none), so
     * a frame's Python row and the history's meet in one cache and Python's sharing rules apply. */
    c->aux = aux_share != NULL ? aux_share((vtp_row *)r) : NULL;
    c->aux2 = NULL;
    c->ext = NULL;
    c->charge = 0;
    c->flags = 0;
    c->nruns = n;
    c->pad_ = 0;
    memcpy(c->cells, runs, (size_t)n * sizeof(struct vtp_crun));
    memcpy(c->cells + (size_t)n * sizeof(struct vtp_crun), txt, occ);
    BUMP(e, allocations, 1);
    live_add(bytes);
    BUMP(e, hist_compacted, 1);
    BUMP(e, hist_compact_saved, row_bytes(r->cap) > bytes ? row_bytes(r->cap) - bytes : 0);
    return c;
}

/* Whether writing n cells at x would cut a wide glyph: some cell written over is a wide,
 * continuation or spacer cell, or the cell after is the continuation of a glyph written over. */
static int wide_clash(const vtp_row *r, uint32_t x, uint32_t n, uint32_t cols) {
    if (!(r->flags & VTP_ROW_WIDE))
        return 0;
    const uint32_t stop = x + n < cols ? x + n : cols;
    for (uint32_t c = x; c < stop; c++)
        if (cell_role(r, c) != VTP_ROLE_NORMAL)
            return 1;
    return x + n < cols && cell_role(r, x + n) == VTP_ROLE_CONTINUATION;
}

/* ---- style table ----------------------------------------------------------------------- */

static inline uint32_t style_hash(const vtp_style *s) {
    uint32_t h = s->fg * 0x9e3779b1u;
    h ^= s->bg * 0x85ebca6bu + 0x7f4a7c15u + (h << 6) + (h >> 2);
    h ^= s->underline_color * 0xc2b2ae35u + 0x7f4a7c15u + (h << 6) + (h >> 2);
    h ^= s->attrs * 0x27d4eb2fu + 0x7f4a7c15u + (h << 6) + (h >> 2);
    h ^= h >> 15;
    h *= 0x2c1b3c6du;
    h ^= h >> 12;
    return h;
}

static inline int style_eq(const vtp_style *a, const vtp_style *b) {
    return a->fg == b->fg && a->bg == b->bg && a->underline_color == b->underline_color &&
           a->attrs == b->attrs;
}

static inline vtp_style *style_slot(const vtp_styles *t, uint32_t id) {
    return &t->chunk[id / VTP_STYLE_CHUNK][id % VTP_STYLE_CHUNK];
}

/* Style tables are physical memory a row handle pins, so they count in live_bytes: the table header, its
 * hash index, and each chunk of styles with the chunk of host-object slots beside it. */
static inline size_t styles_chunk_bytes(void) {
    return VTP_STYLE_CHUNK * (sizeof(vtp_style) + sizeof(void *));
}
static inline size_t styles_fixed_bytes(const vtp_styles *t) {
    return sizeof *t + (size_t)t->index_cap * sizeof *t->index;
}

static int styles_add_chunk(vtp_styles *t, uint32_t chunk) {
    if (t->chunk[chunk] != NULL)
        return 0;
    vtp_style *items = calloc(VTP_STYLE_CHUNK, sizeof *items);
    void **aux = calloc(VTP_STYLE_CHUNK, sizeof *aux);
    if (items == NULL || aux == NULL) {
        free(items);
        free(aux);
        return -1;
    }
    t->aux[chunk] = aux;
    __atomic_store_n(&t->chunk[chunk], items, __ATOMIC_RELEASE);
    live_add(styles_chunk_bytes());
    return 0;
}

static vtp_styles *styles_new(void) {
    vtp_styles *t = calloc(1, sizeof *t);
    if (t == NULL)
        return NULL;
    t->refs = 1;
    t->cap = VTP_STYLE_CHUNK * VTP_STYLE_CHUNKS;
    t->index_cap = 64;
    t->index = calloc(t->index_cap, sizeof *t->index);
    if (t->index == NULL || styles_add_chunk(t, 0) != 0) {
        free(t->index);
        free(t);
        return NULL;
    }
    /* Id zero is the default style. */
    t->index[style_hash(style_slot(t, 0)) & (t->index_cap - 1)] = 1;
    t->count = 1;
    live_add(styles_fixed_bytes(t));
    return t;
}

static void styles_unref(vtp_styles *t) {
    if (t == NULL || FAS(&t->refs, 1u) != 1)
        return;
    for (uint32_t c = 0; c < VTP_STYLE_CHUNKS; c++) {
        if (t->chunk[c] == NULL)
            continue;
        if (aux_release != NULL)
            for (uint32_t i = 0; i < VTP_STYLE_CHUNK; i++)
                if (t->aux[c][i] != NULL)
                    aux_release(t->aux[c][i]);
        free(t->aux[c]);
        free(t->chunk[c]);
        live_sub(styles_chunk_bytes());
    }
    live_sub(styles_fixed_bytes(t));
    free(t->index);
    free(t);
}

static int styles_grow_index(vtp_styles *t) {
    const uint32_t cap = t->index_cap * 2;
    uint32_t *index = calloc(cap, sizeof *index);
    if (index == NULL)
        return -1;
    for (uint32_t id = 0; id < t->count; id++) {
        uint32_t slot = style_hash(style_slot(t, id)) & (cap - 1);
        while (index[slot])
            slot = (slot + 1) & (cap - 1);
        index[slot] = id + 1;
    }
    free(t->index);
    live_add((size_t)(cap - t->index_cap) * sizeof *index);
    t->index = index;
    t->index_cap = cap;
    return 0;
}

static int32_t styles_intern(vtp_styles *t, const vtp_style *s) {
    uint32_t slot = style_hash(s) & (t->index_cap - 1);
    while (t->index[slot]) {
        const uint32_t id = t->index[slot] - 1;
        if (style_eq(style_slot(t, id), s))
            return (int32_t)id;
        slot = (slot + 1) & (t->index_cap - 1);
    }
    if (t->count >= t->cap)
        return -1;
    if (styles_add_chunk(t, t->count / VTP_STYLE_CHUNK) != 0)
        return -1;
    if ((t->count + 1) * 2 > t->index_cap) {
        if (styles_grow_index(t) != 0)
            return -1;
        slot = style_hash(s) & (t->index_cap - 1);
        while (t->index[slot])
            slot = (slot + 1) & (t->index_cap - 1);
    }
    const uint32_t id = t->count++;
    *style_slot(t, id) = *s;
    t->index[slot] = id + 1;
    return (int32_t)id;
}

void vtp_style_get(const vtp_styles *t, uint32_t id, vtp_style *out) { *out = *style_slot(t, id); }

void *vtp_style_aux(const vtp_styles *t, uint32_t id) {
    return __atomic_load_n(&t->aux[id / VTP_STYLE_CHUNK][id % VTP_STYLE_CHUNK], __ATOMIC_ACQUIRE);
}

void *vtp_style_aux_install(vtp_styles *t, uint32_t id, void *aux) {
    void **slot = &t->aux[id / VTP_STYLE_CHUNK][id % VTP_STYLE_CHUNK];
    void *expected = NULL;
    if (__atomic_compare_exchange_n(slot, &expected, aux, 0, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE))
        return aux;
    return expected;
}

static inline uint32_t style_cap_of(const vtp_engine *e) {
    const uint32_t full = VTP_STYLE_CHUNK * VTP_STYLE_CHUNKS;
    return e->limits.style_cap && e->limits.style_cap < full ? e->limits.style_cap : full;
}

void vtp_styles_begin(vtp_engine *e) {
    vtp_styles *fresh = styles_new();
    if (fresh == NULL) {
        e->failed = 1;
        return;
    }
    fresh->cap = style_cap_of(e);
    styles_unref(e->styles);
    e->styles = fresh;
}

void vtp_styles_restore(vtp_engine *e, vtp_styles *s) {
    if (e == NULL || s == NULL || e->styles == s)
        return;
    vtp_styles_retain(s);
    styles_unref(e->styles);
    e->styles = s;
}

vtp_styles *vtp_engine_styles(vtp_engine *e) { return e->styles; }

int32_t vtp_style_intern(vtp_engine *e, const vtp_style *s) {
    const uint32_t before = e->styles->count;
    const int32_t id = styles_intern(e->styles, s);
    if (id >= 0 && e->styles->count != before)
        BUMP(e, styles_interned, 1);
    return id;
}


/* ---- history ring --------------------------------------------------------------------- */

static inline int hist_enabled(const vtp_engine *e) {
    return !(e->options & VTP_OPT_NEGATIVE) && e->limits.hist_rows > 0;
}

static void hview_unref(vtp_hview *v);
static void hview_release(vtp_engine *e, vtp_hview *v);

/* Release one holder of a chunk. When the engine holds the last reference, row blocks nobody else
 * references go back to the spare list, so a full ring scrolls without allocating. */
static void chunk_unref(vtp_engine *e, vtp_hchunk *c) {
    if (e != NULL && ATOMIC_LOAD(&c->refs) == 1) {
        for (uint32_t i = 0; i < c->n; i++) {
            vtp_row *r = c->rows[i];
            if (row_refs(r) == 1 && r->cap >= e->cols && e->nspare < VTP_SPARE) {
                aux_clear(r);
                ext_free(r); /* a pooled block holds no host Cell and no link */
                e->spare[e->nspare++] = r;
                BUMP(e, hist_recycled, 1);
            } else {
                row_unref(r);
            }
        }
        styles_unref(c->styles);
        live_sub(sizeof *c);
        free(c);
        return;
    }
    if (FAS(&c->refs, 1u) != 1)
        return;
    for (uint32_t i = 0; i < c->n; i++)
        row_unref(c->rows[i]);
    styles_unref(c->styles);
    live_sub(sizeof *c);
    free(c);
}

/* Release a view. With the owning engine, chunks no live ring holds any more recycle their row
 * blocks; without it (any other thread) they are freed. */
static void hview_release(vtp_engine *e, vtp_hview *v) {
    if (v == NULL || FAS(&v->refs, 1u) != 1)
        return;
    for (uint32_t i = 0; i < v->nspans; i++)
        chunk_unref(e, v->spans[i].chunk);
    if (v->aux != NULL && aux_release != NULL)
        aux_release(v->aux);
    live_sub(sizeof *v + sizeof(struct vtp_hspan) * v->nspans);
    free(v);
}

static void hview_unref(vtp_hview *v) { hview_release(NULL, v); }

static vtp_hchunk *chunk_new(vtp_engine *e) {
    vtp_hchunk *c = malloc(sizeof *c);
    if (c == NULL)
        return NULL;
    c->refs = 1;
    c->n = 0;
    c->styles = e->styles;
    ATOMIC_ADD(&e->styles->refs, 1u);
    BUMP(e, allocations, 1);
    live_add(sizeof *c);
    return c;
}

static int hc_room(vtp_engine *e) {
    if (e->hc_head + e->hc_len < e->hc_cap)
        return 0;
    if (e->hc_head > 0) {
        memmove(e->hc, e->hc + e->hc_head, sizeof *e->hc * e->hc_len);
        e->hc_head = 0;
        if (e->hc_len < e->hc_cap)
            return 0;
    }
    const uint32_t cap = e->hc_cap ? e->hc_cap * 2 : 8;
    vtp_hchunk **grown = realloc(e->hc, sizeof *grown * cap);
    if (grown == NULL)
        return -1;
    e->hc = grown;
    e->hc_cap = cap;
    return 0;
}

/* The cached view describes one archive generation; once the archive moves on, only the
 * publications that hold it keep it (and the chunks it pins) alive. */
static void hview_drop_stale(vtp_engine *e) {
    if (e->hview != NULL && e->hview_gen != e->hgen) {
        vtp_hview *v = e->hview;
        e->hview = NULL;
        hview_release(e, v);
    }
}

/* Drop leading chunks no live row remains in, except an appendable last chunk. */
static void hist_drop_exhausted(vtp_engine *e) {
    while (e->hc_len) {
        vtp_hchunk *c = e->hc[e->hc_head];
        if (e->hfirst < c->n || (e->hc_len == 1 && c->n < VTP_HCHUNK))
            break;
        e->hc_head++;
        e->hc_len--;
        e->hfirst = 0;
        chunk_unref(e, c);
    }
    if (e->hc_len == 0)
        e->hc_head = 0;
}

static void hist_evict_front(vtp_engine *e) {
    vtp_hchunk *c = e->hc[e->hc_head];
    e->hbytes -= row_cost(e, c->rows[e->hfirst]);
    e->hcount--;
    e->hfirst++;
    e->hgen++;
    hview_drop_stale(e);
    BUMP(e, hist_evicted, 1);
    hist_drop_exhausted(e);
}

/* Append a row block (the caller's reference moves into the ring) without applying any cap. */
static int hist_append(vtp_engine *e, vtp_row *row, uint64_t cost) {
    vtp_hchunk *tail = e->hc_len ? e->hc[e->hc_head + e->hc_len - 1] : NULL;
    if (tail == NULL || tail->n == VTP_HCHUNK || tail->styles != e->styles) {
        if (hc_room(e) < 0)
            return -1;
        tail = chunk_new(e);
        if (tail == NULL)
            return -1;
        e->hc[e->hc_head + e->hc_len++] = tail;
        hist_drop_exhausted(e);
    }
    tail->rows[tail->n++] = row;
    if (row->flags & VTP_ROW_WIDE)
        e->hist_wide = e->wide_seen = 1;
    e->hcount++;
    e->hbytes += cost;
    e->hgen++;
    hview_drop_stale(e);
    return 0;
}

static void hist_trim(vtp_engine *e) {
    while (e->hcount > e->limits.hist_rows || e->hbytes > e->limits.hist_bytes)
        hist_evict_front(e);
}

/* Archive a viewport row that scrolled off the top: Grid.remember. */
static void spare_put(vtp_engine *e, vtp_row *row);

static int hist_push(vtp_engine *e, vtp_row *row) {
    const uint64_t cost = row_cost(e, row);
#ifndef VTP_COMPACT_ALWAYS
    if (e->retained)
#endif
    {
        /* Publications the host retains pin the archive, so its rows cannot be recycled. The
         * ring takes a compact copy; the full block goes back to the viewport when no
         * publication holds it, and is freed with the last publication that does. */
        vtp_row *compact = row_compact(e, row);
        if (compact != NULL) {
            spare_put(e, row);
            row = compact;
        }
    }
    if (hist_append(e, row, cost) < 0) {
        row_unref(row);
        e->failed = 1;
        return -1;
    }
    BUMP(e, hist_pushed, 1);
    hist_trim(e);
    return 0;
}

static void hist_release_all(vtp_engine *e) {
    while (e->hc_len) {
        vtp_hchunk *c = e->hc[e->hc_head++];
        e->hc_len--;
        chunk_unref(NULL, c);
    }
    e->hc_head = 0;
    e->hfirst = 0;
    e->hcount = e->hbytes = 0;
    e->hist_wide = 0;
    e->hgen++;
    if (e->hview != NULL) {
        hview_unref(e->hview);
        e->hview = NULL;
    }
}

void vtp_hist_clear(vtp_engine *e) { hist_release_all(e); }

void vtp_hist_info(const vtp_engine *e, uint64_t *count, uint64_t *bytes, uint64_t *generation) {
    *count = e->hcount;
    *bytes = e->hbytes;
    *generation = e->hgen;
}

/* A retained view of the live rows, shared by every publication until the archive changes. */
static vtp_hview *hist_view_get(vtp_engine *e) {
    if (e->hcount == 0)
        return NULL;
    if (e->hview != NULL && e->hview_gen == e->hgen) {
        ATOMIC_ADD(&e->hview->refs, 1u);
        return e->hview;
    }
    vtp_hview *v = malloc(sizeof *v + sizeof(struct vtp_hspan) * e->hc_len);
    if (v == NULL) {
        e->failed = 1;
        return NULL;
    }
    BUMP(e, allocations, 1);
    BUMP(e, hist_views, 1);
    live_add(sizeof *v + sizeof(struct vtp_hspan) * e->hc_len);
    v->refs = 2; /* the engine's cache and the caller */
    v->aux = NULL;
    v->nspans = e->hc_len;
    v->count = e->hcount;
    v->bytes = e->hbytes;
    for (uint32_t k = 0; k < e->hc_len; k++) {
        vtp_hchunk *c = e->hc[e->hc_head + k];
        ATOMIC_ADD(&c->refs, 1u);
        v->spans[k].chunk = c;
        v->spans[k].start = k == 0 ? e->hfirst : 0;
        v->spans[k].stop = c->n;
    }
    if (e->hview != NULL)
        hview_unref(e->hview);
    e->hview = v;
    e->hview_gen = e->hgen;
    return v;
}

/* Replace the last archived row with a copy whose wrap flag is clear: Grid._end_incoming(0). A
 * publication that holds the row keeps the old one, so the chunk is copied first when shared. */
static int hist_unwrap_last(vtp_engine *e) {
    if (e->hcount == 0)
        return 0;
    vtp_hchunk *tail = e->hc[e->hc_head + e->hc_len - 1];
    vtp_row *old = tail->rows[tail->n - 1];
    if (!old->wrapped)
        return 0;
    vtp_row *copy;
    if (old->cap == 0) {
        const size_t bytes = crow_bytes(old->nruns, old->occ);
        copy = malloc(bytes);
        if (copy == NULL) {
            e->failed = 1;
            return -1;
        }
        memcpy(copy, old, bytes);
        copy->refs = 1;
        copy->aux = copy->aux2 = NULL;
        BUMP(e, allocations, 1);
        live_add(bytes);
    } else {
        copy = row_new(e, old->occ ? old->occ : 1);
        if (copy == NULL) {
            e->failed = 1;
            return -1;
        }
        memcpy(copy->cells, old->cells, (size_t)old->occ * VTP_COLUMN);
        copy->occ = old->occ;
        copy->identity = old->identity;
        copy->charge = old->charge;
        copy->flags = old->flags;
        if (old->ext != NULL && (copy->ext = ext_clone(old->ext)) == NULL) {
            row_unref(copy);
            e->failed = 1;
            return -1;
        }
    }
    copy->wrapped = 0;
    if (ATOMIC_LOAD(&tail->refs) > 1) {
        vtp_hchunk *clone = chunk_new(e);
        if (clone == NULL) {
            row_unref(copy);
            e->failed = 1;
            return -1;
        }
        styles_unref(clone->styles);
        clone->styles = tail->styles;
        ATOMIC_ADD(&clone->styles->refs, 1u);
        for (uint32_t i = 0; i < tail->n; i++) {
            clone->rows[i] = tail->rows[i];
            row_ref(clone->rows[i]);
        }
        clone->n = tail->n;
        e->hc[e->hc_head + e->hc_len - 1] = clone;
        chunk_unref(NULL, tail);
        tail = clone;
    }
    tail->rows[tail->n - 1] = copy;
    row_unref(old);
    e->hgen++;
    hview_drop_stale(e);
    e->changed = 1;
    BUMP(e, hist_replaced, 1);
    return 0;
}

/* Give a row block nobody holds back to the viewport's spare list, or free it. */
static void spare_put(vtp_engine *e, vtp_row *row) {
    if (row->cap >= e->cols && e->nspare < VTP_SPARE && row_refs(row) == 1) {
        aux_clear(row);
        ext_free(row); /* a pooled block holds no host Cell and no link */
        e->spare[e->nspare++] = row;
        BUMP(e, hist_recycled, 1);
    } else {
        row_unref(row);
    }
}

static vtp_row *spare_row(vtp_engine *e) {
    if (e->nspare) {
        vtp_row *r = e->spare[--e->nspare];
        r->refs = 1;
        r->occ = 0;
        r->epoch = 0;
        r->identity = 0;
        r->wrapped = 0;
        r->aux = NULL;
        r->aux2 = NULL;
        r->charge = 0;
        r->flags = 0;
        ext_free(r);
        return r;
    }
    return row_new(e, e->cols);
}

/* ---- snapshots ------------------------------------------------------------------------- */

/* Release a publication. The owning engine passes itself when it replaces its latest one, so the
 * last holder of an evicted chunk is the engine and the chunk's row blocks recycle. */
static void snap_release(vtp_engine *e, vtp_snap *s) {
    if (FAS(&s->refs, 1u) != 1)
        return;
    for (uint32_t i = 0; i < s->nrows; i++)
        row_unref(s->rows[i]);
    hview_release(e, s->hv);
    styles_unref(s->styles);
    live_sub(sizeof(vtp_snap) + sizeof(vtp_row *) * s->nrows);
    free(s);
}

static void snap_unref(vtp_snap *s) { snap_release(NULL, s); }

/* ---- viewport ------------------------------------------------------------------------- */

static inline uint32_t slot_of(const vtp_engine *e, uint32_t y) {
    uint32_t slot = e->base + y;
    return slot >= e->rows ? slot - e->rows : slot;
}

static vtp_row *freeze(vtp_engine *e, const vtp_row *work);

static vtp_row *writable(vtp_engine *e, uint32_t y) {
    const uint32_t slot = slot_of(e, y);
    vtp_row *r = e->view[slot];
    if (e->strategy == VTP_COPY) {
        e->dirty[slot] = 1;
        r->charge = 0;
        return r;
    }
    if (r->epoch == e->epoch) {
        r->charge = 0;
        return r;
    }
    if (row_refs(r) > 1) {
        vtp_row *copy = row_new(e, e->cols);
        if (copy == NULL) {
            e->failed = 1;
            return NULL;
        }
        memcpy(copy->cells, r->cells, (size_t)r->occ * VTP_COLUMN);
        copy->occ = r->occ;
        copy->wrapped = r->wrapped;
        copy->identity = r->identity;
        copy->epoch = e->epoch;
        copy->flags = r->flags;
        if (r->ext != NULL && (copy->ext = ext_clone(r->ext)) == NULL) {
            row_unref(copy);
            e->failed = 1;
            return NULL;
        }
        BUMP(e, rows_copied, 1);
        BUMP(e, bytes_copied, (uint64_t)r->occ * VTP_COLUMN);
        e->view[slot] = copy;
        row_unref(r);
        return copy;
    }
    aux_clear(r);
    r->epoch = e->epoch;
    r->charge = 0;
    return r;
}

/* Reverse wrap needs autowrap: the host sets the option from its other conditions. */
static inline int reverse_wrap(const vtp_engine *e) {
    return (e->options & VTP_OPT_REVERSE_WRAP) && !(e->options & VTP_OPT_NOWRAP);
}

static inline void put_u32(uint8_t *p, uint32_t v) { memcpy(p, &v, 4); }
static inline void put_i64(uint8_t *p, int64_t v) { memcpy(p, &v, 8); }

static void fill_gap(vtp_row *r, uint32_t col) {
    if (col > r->occ) {
        memset(r->cells + (size_t)r->occ * VTP_COLUMN, 0, (size_t)(col - r->occ) * VTP_COLUMN);
        r->occ = col;
    }
}

/* A fresh row below the viewport: default cells, or cells that carry the pen's background. */
static void blank_row(const vtp_engine *e, vtp_row *r) {
    r->occ = 0;
    r->wrapped = 0;
    r->flags = 0;
    r->charge = 0;
    ext_free(r);
    if (e->pen_bg != 0) {
        uint8_t *dst = r->cells;
        for (uint32_t i = 0; i < e->cols; i++, dst += VTP_COLUMN) {
            put_u32(dst, 0);
            put_u32(dst + 4, e->pen_bg);
            put_i64(dst + 8, 0);
        }
        r->occ = e->cols;
    }
}

/* Grid.scrolled_total gets an instance attribute the first time it changes: remember what came first. */
static inline void note_scrolled(vtp_engine *e) {
    if (!e->scr_seen) {
        e->scr_seen = 1;
        e->scr_touched = (int)(e->touched & 1u);
    }
}

/* Move every row up one and expose a new blank row; the old top row leaves the viewport. */
static int scroll_up(vtp_engine *e) {
    const uint32_t slot = e->base;
    vtp_row *top = e->view[slot];
    e->sequence++;
    const int archive = hist_enabled(e);
    if (e->strategy == VTP_COPY) {
        vtp_row *keep = NULL;
        if (archive) {
            if (!e->dirty[slot] && e->sealed[slot] != NULL) {
                keep = e->sealed[slot];
                e->sealed[slot] = NULL;
            } else {
                keep = freeze(e, top);
                if (keep == NULL) {
                    e->failed = 1;
                    return -1;
                }
            }
        }
        blank_row(e, top);
        top->identity = e->sequence;
        if (e->sealed[slot] != NULL) {
            row_unref(e->sealed[slot]);
            e->sealed[slot] = NULL;
        }
        e->dirty[slot] = 1;
        if (keep != NULL && hist_push(e, keep) < 0)
            return -1;
    } else if (archive) {
        vtp_row *fresh = spare_row(e);
        if (fresh == NULL) {
            e->failed = 1;
            return -1;
        }
        blank_row(e, fresh);
        fresh->identity = e->sequence;
        fresh->epoch = e->epoch;
        e->view[slot] = fresh;
        if (hist_push(e, top) < 0)
            return -1;
    } else if (row_refs(top) == 1) {
        aux_clear(top);
        blank_row(e, top);
        top->identity = e->sequence;
        top->epoch = e->epoch;
    } else {
        vtp_row *fresh = row_new(e, e->cols);
        if (fresh == NULL) {
            e->failed = 1;
            return -1;
        }
        blank_row(e, fresh);
        fresh->identity = e->sequence;
        fresh->epoch = e->epoch;
        e->view[slot] = fresh;
        row_unref(top);
    }
    e->base = slot + 1 == e->rows ? 0 : slot + 1;
    if (!(e->options & VTP_OPT_NEGATIVE)) {
        e->scrolled++;
        note_scrolled(e);
    }
    BUMP(e, scrolls, 1);
    e->changed = 1;
    return 0;
}

/* Whether Grid._end_incoming would repair a wide glyph's spacer on this row: the engine leaves that to
 * the host. */
static inline int spacer_wrapped(const vtp_engine *e, uint32_t y) {
    const vtp_row *r = e->view[slot_of(e, y)];
    return r->wrapped && (r->flags & VTP_ROW_WIDE) && cell_role(r, e->cols - 1) == VTP_ROLE_SPACER;
}

/* Whether a scroll inside a margin region would need the host's spacer repair. */
static int region_blocked(const vtp_engine *e, int wrapping) {
    if (!e->wide_seen || (e->top == 0 && e->bottom + 1 == e->rows))
        return 0;
    const uint32_t first = e->top, end = e->bottom + 1;
    const int archives = !(e->options & VTP_OPT_NEGATIVE) && (first == 0 || (e->options & VTP_OPT_TOP_HISTORY));
    if (first && (spacer_wrapped(e, first - 1) || (archives && spacer_wrapped(e, first))))
        return 1;
    return end < e->rows && !wrapping && spacer_wrapped(e, end - 1);
}

static int unwrap_row(vtp_engine *e, uint32_t y) {
    if (!e->view[slot_of(e, y)]->wrapped)
        return 0;
    vtp_row *r = writable(e, y);
    if (r == NULL)
        return -1;
    r->wrapped = 0;
    e->changed = 1;
    return 0;
}

/* Grid.scroll(1) inside the margins [top, bottom] at full width: rows move up, the top row leaves
 * the region (into the archive when the primary buffer's region starts at the first row, or the
 * profile says so), and a blank row enters at the bottom. The caller has checked region_blocked. */
static int scroll_region(vtp_engine *e, int wrapping) {
    const uint32_t first = e->top, last = e->bottom, end = last + 1;
    const int archives = !(e->options & VTP_OPT_NEGATIVE) && (first == 0 || (e->options & VTP_OPT_TOP_HISTORY));
    if (first && (unwrap_row(e, first - 1) < 0 || (archives && unwrap_row(e, first) < 0)))
        return -1;
    if (end < e->rows && !wrapping && unwrap_row(e, last) < 0)
        return -1;
    const uint32_t slot = slot_of(e, first);
    vtp_row *gone = e->view[slot];
    e->sequence++;
    const int archive = archives && hist_enabled(e);
    vtp_row *fresh = NULL;      /* the row entering at the bottom */
    vtp_row *keep = NULL;       /* the row going to the archive */
    if (e->strategy == VTP_COPY) {
        if (archive) {
            if (!e->dirty[slot] && e->sealed[slot] != NULL) {
                keep = e->sealed[slot];
                e->sealed[slot] = NULL;
            } else if ((keep = freeze(e, gone)) == NULL) {
                e->failed = 1;
                return -1;
            }
        }
        if (e->sealed[slot] != NULL) {
            row_unref(e->sealed[slot]);
            e->sealed[slot] = NULL;
        }
        aux_clear(gone);
        blank_row(e, gone);
        gone->identity = e->sequence;
        fresh = gone;
    } else if (archive) {
        if ((fresh = spare_row(e)) == NULL) {
            e->failed = 1;
            return -1;
        }
        blank_row(e, fresh);
        fresh->identity = e->sequence;
        fresh->epoch = e->epoch;
        keep = gone;
    } else if (row_refs(gone) == 1) {
        aux_clear(gone);
        blank_row(e, gone);
        gone->identity = e->sequence;
        gone->epoch = e->epoch;
        fresh = gone;
    } else {
        if ((fresh = row_new(e, e->cols)) == NULL) {
            e->failed = 1;
            return -1;
        }
        blank_row(e, fresh);
        fresh->identity = e->sequence;
        fresh->epoch = e->epoch;
        row_unref(gone);
    }
    for (uint32_t y = first; y < last; y++) {
        const uint32_t to = slot_of(e, y), from = slot_of(e, y + 1);
        e->view[to] = e->view[from];
        if (e->strategy == VTP_COPY) {
            e->sealed[to] = e->sealed[from];
            e->dirty[to] = e->dirty[from];
        }
    }
    const uint32_t bottom_slot = slot_of(e, last);
    e->view[bottom_slot] = fresh;
    if (e->strategy == VTP_COPY) {
        e->sealed[bottom_slot] = NULL;
        e->dirty[bottom_slot] = 1;
    }
    if (keep != NULL && hist_push(e, keep) < 0)
        return -1;
    if (archives && !(e->options & VTP_OPT_NEGATIVE)) {
        e->scrolled++;
        note_scrolled(e);
    }
    BUMP(e, scrolls, 1);
    e->changed = 1;
    return 0;
}

/* Grid.newline without the carriage return: scroll at the bottom margin, else move down. Returns
 * 0, PUT_BLOCKED when the host must repair a spacer first (nothing changed), or PUT_FAIL. */
static int line_feed(vtp_engine *e, int wrapping) {
    if (e->y == e->bottom) {
        if (e->top == 0 && e->bottom + 1 == e->rows)
            return scroll_up(e) < 0 ? -1 : 0;
        if (region_blocked(e, wrapping))
            return 1;
        return scroll_region(e, wrapping) < 0 ? -1 : 0;
    }
    if (e->y + 1 < e->rows)
        e->y++;
    return 0;
}

/* Rewrite the pen ids of a row's cells through map; y is the viewport row, for the mutation build. */
static void renumber_pens(vtp_row *r, const uint32_t *map, uint32_t y) {
    (void)y;
    for (uint32_t i = 0; i < r->occ; i++) {
        uint8_t *cell = r->cells + (size_t)i * VTP_COLUMN + 4;
        uint32_t pen;
        memcpy(&pen, cell, 4);
        pen = map[pen];
        memcpy(cell, &pen, 4);
    }
}

/* Under "copy" the frozen row of a clean slot is copied to take the new pen numbers: the latest publication may hold
 * the original with the old ones. The copy shares the original's row cache, so it stays the row the host knows and a
 * held frame's Python row stays the one the checkpoint and the next frame show. Returns 0, or -1 when memory ran out
 * (the engine is then failed). */
static int renumber_frozen(vtp_engine *e, uint32_t slot, const uint32_t *map, uint32_t y) {
    vtp_row *held = e->sealed[slot];
    vtp_row *copy = freeze(e, held);
    if (copy == NULL) {
        e->failed = 1;
        return -1;
    }
    copy->aux = aux_share != NULL ? aux_share(held) : NULL;
    renumber_pens(copy, map, y);
    e->sealed[slot] = copy;
    row_unref(held);
    return 0;
}

/* The style table is full. Pens index a table that publications and archived rows share, so a slot
 * is never reused in place. Instead the viewport and the current pen move to a fresh table that
 * holds only the styles they use; snapshots and archive chunks keep the table they were made
 * under. Returns 0, or -1 when the styles in use would not leave the fresh table room to grow. */
static int styles_rollover(vtp_engine *e) {
    vtp_styles *old = e->styles;
    const uint32_t cap = style_cap_of(e);
    uint32_t *map = malloc(sizeof *map * (old->count ? old->count : 1));
    uint32_t *used = malloc(sizeof *used * (old->count ? old->count : 1));
    if (map == NULL || used == NULL) {
        free(map);
        free(used);
        e->failed = 1;
        return -1;
    }
    memset(map, 0xff, sizeof *map * old->count);
    map[0] = 0;
    uint32_t n = 0;
    int rows_with_pens = 0;
    for (uint32_t y = 0; y < e->rows; y++) {
        const vtp_row *r = e->view[slot_of(e, y)];
        for (uint32_t i = 0; i < r->occ; i++) {
            uint32_t pen;
            memcpy(&pen, r->cells + (size_t)i * VTP_COLUMN + 4, 4);
            if (pen != 0) {
                rows_with_pens = 1;
                if (map[pen] == UINT32_MAX) {
                    map[pen] = 0;
                    used[n++] = pen;
                }
            }
        }
    }
    const uint32_t keep[2] = {e->pen, e->pen_bg};
    for (int k = 0; k < 2; k++) {
        if (keep[k] != 0 && map[keep[k]] == UINT32_MAX) {
            map[keep[k]] = 0;
            used[n++] = keep[k];
        }
    }
    vtp_styles *fresh = (uint64_t)n * 2 > cap ? NULL : styles_new();
    if (fresh == NULL) {
        free(map);
        free(used);
        return -1;
    }
    fresh->cap = cap;
    for (uint32_t k = 0; k < n; k++) {
        const int32_t id = styles_intern(fresh, style_slot(old, used[k]));
        if (id < 0) {
            styles_unref(fresh);
            free(map);
            free(used);
            return -1;
        }
        map[used[k]] = (uint32_t)id;
    }
    free(used);
    if (rows_with_pens) {
        for (uint32_t y = 0; y < e->rows; y++) {
            const vtp_row *probe = e->view[slot_of(e, y)];
            int uses = 0;
            for (uint32_t i = 0; i < probe->occ && !uses; i++) {
                uint32_t pen;
                memcpy(&pen, probe->cells + (size_t)i * VTP_COLUMN + 4, 4);
                uses = pen != 0;
            }
            if (!uses)
                continue;
            /* Renumbering pens leaves the picture alone, so a row keeps the host row it has. A row nobody else holds is
             * renumbered in place. A row a snapshot or a handle holds is copied to take the new numbers and shares the
             * original's row cache; its epoch is stale, so the first write drops the cache like any sealed row. Under
             * "copy" the working row is private and a clean slot's frozen row is replaced (renumber_frozen). */
            const uint32_t slot = slot_of(e, y);
            vtp_row *shared = e->view[slot];
            vtp_row *r = shared;
            if (e->strategy == VTP_COPY) {
                r->charge = 0;
                if (!e->dirty[slot] && e->sealed[slot] != NULL && renumber_frozen(e, slot, map, y) < 0) {
                    styles_unref(fresh);
                    free(map);
                    return -1;
                }
            } else if (row_refs(shared) > 1) {
                void *share = shared->epoch != e->epoch && aux_share != NULL ? aux_share(shared) : NULL;
                r = writable(e, y);
                if (r == NULL) {
                    if (share != NULL && aux_release != NULL)
                        aux_release(share);
                    styles_unref(fresh);
                    free(map);
                    return -1;
                }
                if (share != NULL) {
                    if (r != shared && r->aux == NULL) {
                        r->aux = share;
                        r->epoch = 0;
                    } else if (aux_release != NULL) {
                        aux_release(share);
                    }
                }
            } else {
                r->charge = 0;
            }
            renumber_pens(r, map, y);
        }
    }
    e->pen = map[e->pen];
    e->pen_bg = map[e->pen_bg];
    free(map);
    e->styles = fresh;
    styles_unref(old);
    e->changed = 1;
    BUMP(e, styles_rolled, 1);
    return 0;
}

/* ---- text ----------------------------------------------------------------------------- */

static inline size_t printable_run(const uint8_t *p, size_t n) {
    size_t i = 0;
    for (; i + 8 <= n; i += 8) {
        uint64_t v;
        memcpy(&v, p + i, 8);
        const uint64_t low = (v - 0x2020202020202020ull) & ~v & 0x8080808080808080ull;
        const uint64_t high = ((v + 0x0101010101010101ull) | v) & 0x8080808080808080ull;
        if (low | high)
            break;
    }
    while (i < n && p[i] >= 0x20 && p[i] <= 0x7e)
        i++;
    return i;
}

enum { PUT_OK = 0, PUT_BLOCKED = 1, PUT_FAIL = -1 };

static void note_text(vtp_engine *e, vtp_row *r, uint32_t flags);

/* Place a printable run at the cursor with the pen, wrapping at the margin. PUT_FAIL: out of
 * memory. PUT_BLOCKED: the run would overwrite part of a wide glyph, which Python repairs; *done
 * bytes were applied before that point and the host resumes there. */
static int put_run(vtp_engine *e, const uint8_t *p, size_t n, size_t *done) {
    const int64_t step = (e->options & VTP_OPT_NEGATIVE) ? -1 : 1;
    const size_t total = n;
    *done = 0;
    while (n) {
        const int nowrap = (e->options & VTP_OPT_NOWRAP) != 0;
        if (e->pending && nowrap) {
            e->pending = 0; /* Grid.put writes over the last column and clears it */
        } else if (e->pending) {
            /* The row the cursor wraps into must not hold a wide glyph the run would cut. */
            if ((e->y != e->bottom && e->y + 1 < e->rows &&
                 wide_clash(e->view[slot_of(e, e->y + 1)], 0, (uint32_t)(n < e->cols ? n : e->cols), e->cols)) ||
                (e->y == e->bottom && region_blocked(e, 1))) {
                *done = total - n;
                return PUT_BLOCKED;
            }
            e->touched |= 1u, e->lead_len = 0;
            /* Grid.put marks the row soft-wrapped only when the cursor is at the right margin; a
             * pending wrap that survived a widening resize leaves the flag as it finds it cleared. */
            const uint32_t want = e->x + 1 >= e->cols;
            if (e->view[slot_of(e, e->y)]->wrapped != want) {
                vtp_row *cur = writable(e, e->y);
                if (cur == NULL)
                    return PUT_FAIL;
                cur->wrapped = want;
                e->changed = 1;
            }
            e->anchor_row = e->rows;
            if (line_feed(e, 1) < 0)
                return PUT_FAIL;
            e->x = 0;
            e->pending = 0;
        }
        if (nowrap && e->x == e->cols - 1 && n > 1) {
            /* Each further character lands on the last column, so only the final one stays; the
             * ones skipped still take their glyph identities. */
            e->glyph += n - 1;
            p += n - 1;
            n = 1;
        }
        const uint32_t room = e->cols - e->x;
        const uint32_t take = n < room ? (uint32_t)n : room;
        if (wide_clash(e->view[slot_of(e, e->y)], e->x, take, e->cols)) {
            *done = total - n;
            return PUT_BLOCKED;
        }
        vtp_row *r = writable(e, e->y);
        if (r == NULL)
            return PUT_FAIL;
        if (r->ext != NULL)
            ext_clear(r, e->x, e->x + take);
        fill_gap(r, e->x);
        uint8_t *dst = r->cells + (size_t)e->x * VTP_COLUMN;
        int64_t origin = step * (int64_t)(e->glyph + 1);
        const uint32_t pen = e->pen;
        /* A cell written under a hyperlink lives in the row's side table with its link. */
        const uint32_t linked = (e->link != NULL ? EXTRA : 0) | ((e->options & VTP_OPT_PROTECT) ? PROTECTED : 0);
        for (uint32_t i = 0; i < take; i++, dst += VTP_COLUMN, origin += step) {
            put_u32(dst, ((uint32_t)p[i] ^ 32u) | WRITTEN | linked);
            put_u32(dst + 4, pen);
            put_i64(dst + 8, origin);
        }
        if (e->x + take > r->occ)
            r->occ = e->x + take;
        if (e->link != NULL) {
            for (uint32_t i = 0; i < take; i++)
                if (ext_put(r, e->x + i, p + i, 1, e->link) < 0) {
                    e->failed = 1;
                    return PUT_FAIL;
                }
            note_text(e, r, VTP_ROW_UNI);
        }
        e->glyph += take;
        e->anchor_row = e->y;
        e->anchor_col = e->x + take - 1;
        e->last = p[take - 1];
        e->changed = 1;
        p += take;
        n -= take;
        if (e->x + take == e->cols) {
            e->x = e->cols - 1;
            e->pending = !nowrap;
        } else {
            e->x += take;
        }
    }
    *done = total;
    return PUT_OK;
}

static int put_repeat(vtp_engine *e, uint8_t ch, uint32_t count) {
    uint8_t chunk[256];
    memset(chunk, ch, sizeof chunk);
    while (count) {
        const uint32_t n = count < sizeof chunk ? count : (uint32_t)sizeof chunk;
        size_t done;
        const int r = put_run(e, chunk, n, &done);
        if (r != PUT_OK)
            return r;
        count -= n;
    }
    return 0;
}


/* ---- non-ASCII text -------------------------------------------------------------------- */

/* The scalars of the cell at (r, col): one scalar, or the cluster in the side table. */
static int cell_scalars(const vtp_row *r, uint32_t col, uint32_t *cl, uint32_t *n) {
    const uint32_t word = cell_word(r, col);
    if (word & EXTRA) {
        const struct vtp_extent *x = ext_find(r, col);
        if (x == NULL)
            return -1;
        uint32_t k = 0, i = 0;
        while (i < x->len) {
            uint32_t cp;
            const int len = utf8_scan(x->text + i, x->len - i, &cp);
            if (len < 0 || len == 0) {
                if (x->text[i] < 0x80) {
                    cp = x->text[i];
                    cl[k++] = cp;
                    i++;
                    continue;
                }
                return -1;
            }
            cl[k++] = cp;
            i += (uint32_t)len;
        }
        *n = k;
        return 0;
    }
    const uint32_t code = word & CODE21;
    if (code == EMPTY_CODE)
        return -1;
    cl[0] = code ^ 32u;
    *n = 1;
    return 0;
}

static void note_text(vtp_engine *e, vtp_row *r, uint32_t flags) {
    r->flags |= flags;
    if (flags & VTP_ROW_UNI)
        e->uni_seen = 1;
    if (flags & VTP_ROW_WIDE)
        e->wide_seen = 1;
}

static int put_scalar(vtp_engine *e, uint32_t cp);

/* Scalars the engine owns: everything Grid.put handles with default margins, except C1 controls. */
static int scalar_dispatch(vtp_engine *e, uint32_t cp) {
    if (cp >= 0x80 && cp <= 0x9f)
        return PUT_BLOCKED;
    return put_scalar(e, cp);
}

/* Write the cluster cl[0..n) of width span at the cursor with a pen: wrap at the right margin
 * (leaving a spacer for a wide glyph that does not fit), archive, and set the anchor and last
 * graphic. reuse_origin is non-zero when a glyph is rewritten in place; protect is a PROTECTED bit. */
static int place_cluster(vtp_engine *e, uint32_t *cl, uint32_t n, uint32_t span, uint32_t pen,
                         int64_t reuse_origin, uint32_t protect, struct vtp_link *link) {
    const uint32_t cols = e->cols;
    const int nowrap = (e->options & VTP_OPT_NOWRAP) != 0;
    if (nowrap && e->x + span - 1 > cols - 1)
        return PUT_BLOCKED; /* Grid.put substitutes U+FFFD for a glyph that cannot fit */
    const int pending = e->pending != 0 && !nowrap;
    const int wrap = pending || e->x + span - 1 > cols - 1;
    const int spacer = wrap && !pending && span == 2 && e->x == cols - 1;
    uint32_t tx = e->x;
    if (wrap) {
        tx = 0;
        if (spacer && cell_role(e->view[slot_of(e, e->y)], cols - 1) != VTP_ROLE_NORMAL)
            return PUT_BLOCKED;
        /* Below the region's bottom row nothing scrolls: when no row follows either, the wrap lands on the row
         * it leaves. Grid.put then repairs the wide glyphs the cluster overwrites on that row and, for a
         * spacer it wrote in the last column, erases it again (which clears the row's wrapped flag). */
        if (e->y != e->bottom && e->y + 1 >= e->rows &&
            (spacer || wide_clash(e->view[slot_of(e, e->y)], 0, span, cols)))
            return PUT_BLOCKED;
        if (e->y != e->bottom && e->y + 1 < e->rows && wide_clash(e->view[slot_of(e, e->y + 1)], 0, span, cols))
            return PUT_BLOCKED;
        if (e->y == e->bottom && region_blocked(e, 1))
            return PUT_BLOCKED;
    } else if (wide_clash(e->view[slot_of(e, e->y)], tx, span, cols)) {
        return PUT_BLOCKED;
    }
    if (wrap) {
        e->touched |= 1u;
        e->lead_len = 0;
        /* A row the wrap leaves as it is stays the row every frame holds: only a spacer or a changed wrapped flag
         * makes a copy (set_wrapped to the value a row already has is no change in Python either). */
        const uint32_t want = e->x + span - 1 >= cols - 1;
        vtp_row *cur = e->view[slot_of(e, e->y)];
        if (spacer || cur->wrapped != want)
            cur = writable(e, e->y);
        if (cur == NULL)
            return PUT_FAIL;
        if (spacer) {
            fill_gap(cur, cols);
            uint8_t *cell = cur->cells + (size_t)(cols - 1) * VTP_COLUMN;
            if (cur->ext != NULL)
                ext_clear(cur, cols - 1, cols);
            put_u32(cell, EMPTY_CODE | (VTP_ROLE_SPACER << ROLE_SHIFT) | WRITTEN);
            put_u32(cell + 4, e->pen_bg);
            put_i64(cell + 8, 0);
            note_text(e, cur, VTP_ROW_UNI | VTP_ROW_WIDE);
            BUMP(e, spacers, 1);
        }
        /* Grid.put: the row is soft wrapped only when the glyph reaches the right margin; a pending
         * wrap that survived a widening resize leaves the flag as it finds it. */
        if (cur->wrapped != want)
            cur->wrapped = want;
        e->anchor_row = e->rows;
        if (line_feed(e, 1) < 0)
            return PUT_FAIL;
        e->x = 0;
        e->pending = 0;
    }
    vtp_row *r = writable(e, e->y);
    if (r == NULL)
        return PUT_FAIL;
    const uint32_t x = e->x;
    if (r->ext != NULL)
        ext_clear(r, x, x + span);
    fill_gap(r, x + span);
    const int64_t step = (e->options & VTP_OPT_NEGATIVE) ? -1 : 1;
    int64_t origin = reuse_origin;
    if (origin == 0) {
        e->glyph += 1;
        origin = step * (int64_t)e->glyph;
    }
    uint8_t *cell = r->cells + (size_t)x * VTP_COLUMN;
    put_u32(cell, ((cl[0] ^ 32u) & CODE21) | WRITTEN | protect | (span == 2 ? VTP_ROLE_WIDE << ROLE_SHIFT : 0) |
                      (n > 1 || link != NULL ? EXTRA : 0));
    put_u32(cell + 4, pen);
    put_i64(cell + 8, origin);
    uint8_t text[VTP_EXT_TEXT + 4];
    uint32_t tlen = 0;
    for (uint32_t i = 0; i < n; i++)
        tlen += utf8_put(text + tlen, cl[i]);
    if ((n > 1 || link != NULL) && ext_put(r, x, text, tlen, link) < 0) {
        e->failed = 1;
        return PUT_FAIL;
    }
    if (span == 2) {
        /* The continuation of a linked glyph is a linked cell with no text, as Grid.put makes it. */
        put_u32(cell + VTP_COLUMN, EMPTY_CODE | (VTP_ROLE_CONTINUATION << ROLE_SHIFT) | WRITTEN | protect |
                                       (link != NULL ? EXTRA : 0));
        put_u32(cell + VTP_COLUMN + 4, pen);
        put_i64(cell + VTP_COLUMN + 8, origin);
        if (link != NULL && ext_put(r, x + 1, text, 0, link) < 0) {
            e->failed = 1;
            return PUT_FAIL;
        }
        note_text(e, r, VTP_ROW_UNI | VTP_ROW_WIDE);
        BUMP(e, scalars_wide, 1);
    } else if (n > 1) {
        note_text(e, r, VTP_ROW_UNI | VTP_ROW_WIDE);
    } else if (cl[0] >= 0x80 || link != NULL) {
        note_text(e, r, VTP_ROW_UNI);
    }
    if (cl[0] >= 0x80)
        BUMP(e, scalars, 1);
    e->anchor_row = e->y;
    e->anchor_col = x;
    if (n == 1 || (e->options & VTP_OPT_KEEP_LAST)) {
        e->last = (int32_t)cl[0];
    } else {
        e->last = -3;
        memcpy(e->last_u8, text, tlen);
        e->last_len = tlen;
    }
    e->changed = 1;
    const uint32_t end = x + span;
    e->pending = end > cols - 1 && !nowrap;
    e->x = end > cols - 1 ? cols - 1 : end;
    return PUT_OK;
}


/* A join that changes a glyph's width: Grid.put erases the old cell with the old pen's background,
 * moves the cursor onto it and writes the whole cluster again with the old pen, origin and
 * protection. Nothing changes when the engine cannot reproduce what Python repairs on the way. */
static int replace_cell(vtp_engine *e, uint32_t *cl, uint32_t n, uint32_t span, uint32_t old_width) {
    const uint32_t cols = e->cols;
    const uint32_t y = e->anchor_row, x = e->anchor_col;
    vtp_row *ar = e->view[slot_of(e, y)];
    uint32_t word, pen;
    int64_t origin;
    memcpy(&word, ar->cells + (size_t)x * VTP_COLUMN, 4);
    memcpy(&pen, ar->cells + (size_t)x * VTP_COLUMN + 4, 4);
    memcpy(&origin, ar->cells + (size_t)x * VTP_COLUMN + 8, 8);
    if (x + old_width >= cols && cell_role(ar, cols - 1) == VTP_ROLE_SPACER)
        return PUT_BLOCKED;
    if (x == 0) {
        const vtp_row *above = NULL;
        if (y > 0) {
            above = e->view[slot_of(e, y - 1)];
        } else if (e->hcount) {
            const vtp_hchunk *tail = e->hc[e->hc_head + e->hc_len - 1];
            above = tail->rows[tail->n - 1];
        }
        if (x + old_width >= cols ||
            (above != NULL && above->wrapped && cell_role(above, cols - 1) == VTP_ROLE_SPACER))
            return PUT_BLOCKED;
    }
    if (x + span - 1 > cols - 1) {
        /* Wrap and scroll erase with the active background. Python can use the
         * original pen for the entire replacement when the colors differ. */
        if (style_slot(e->styles, pen)->bg != style_slot(e->styles, e->pen)->bg)
            return PUT_BLOCKED;
        /* The widened glyph wraps and leaves a spacer; below the region with no row after it, the wrap lands on this
         * row and place_cluster hands it to the host, which must happen before the old cell is blanked. */
        if (y != e->bottom && y + 1 >= e->rows)
            return PUT_BLOCKED;
        if (y != e->bottom && y + 1 < e->rows && wide_clash(e->view[slot_of(e, y + 1)], 0, span, cols))
            return PUT_BLOCKED;
        if (y == e->bottom && region_blocked(e, 1))
            return PUT_BLOCKED;
    } else if (span > old_width && wide_clash(ar, x + old_width, span - old_width, cols)) {
        return PUT_BLOCKED;
    }
    /* place_cluster refuses a glyph that cannot fit with autowrap off; it must do so before the old
     * cell is blanked, or the hand-back finds a cell the host never emptied. */
    if ((e->options & VTP_OPT_NOWRAP) && x + span - 1 > cols - 1)
        return PUT_BLOCKED;
    int32_t blank_pen = 0;
    const vtp_style *old_style = style_slot(e->styles, pen);
    if (old_style->bg != 0) {
        vtp_style bg = {0, old_style->bg, 0, 0};
        blank_pen = styles_intern(e->styles, &bg);
        if (blank_pen < 0)
            return PUT_BLOCKED;
    }
    /* The rewritten cluster keeps the link of the cell it replaces, not the pen's. */
    const struct vtp_extent *old_entry = ext_find(ar, x);
    struct vtp_link *old_link = link_ref(old_entry != NULL ? old_entry->link : NULL);
    vtp_row *w = writable(e, y);
    if (w == NULL) {
        link_unref(old_link);
        return PUT_FAIL;
    }
    if (w->ext != NULL)
        ext_clear(w, x, x + old_width);
    for (uint32_t c = x; c < x + old_width && c < cols; c++) {
        uint8_t *cell = w->cells + (size_t)c * VTP_COLUMN;
        put_u32(cell, 0);
        put_u32(cell + 4, (uint32_t)blank_pen);
        put_i64(cell + 8, 0);
    }
    if (x + old_width == cols)
        w->wrapped = 0;
    e->y = y;
    e->x = x;
    e->pending = 0;
    e->anchor_row = e->rows;
    e->touched |= 1u;
    e->lead_len = 0;
    e->changed = 1;
    BUMP(e, joins, 1);
    const int placed = place_cluster(e, cl, n, span, pen, origin, word & PROTECTED, old_link);
    link_unref(old_link);
    return placed;
}

static void lead_set(vtp_engine *e, const uint32_t *cl, uint32_t n) {
    uint32_t len = 0;
    for (uint32_t i = 0; i < n; i++)
        len += utf8_put(e->lead + len, cl[i]);
    e->lead_len = len;
}

/* One scalar the engine does not hand back: Grid.put for a pen with no link and no protection,
 * default margins, autowrap on and no insert mode, including the prepend that Grid.leading holds
 * for the next scalar. PUT_BLOCKED changes nothing. */
static int put_scalar_inner(vtp_engine *e, uint32_t cp);

static int put_scalar(vtp_engine *e, uint32_t cp) {
    /* A blocked scalar changes nothing, including the prepend it would have consumed. */
    uint8_t saved[VTP_EXT_TEXT];
    const uint32_t saved_len = e->lead_len, saved_touched = e->touched;
    memcpy(saved, e->lead, saved_len);
    const int placed = put_scalar_inner(e, cp);
    if (placed == PUT_BLOCKED) {
        memcpy(e->lead, saved, saved_len);
        e->lead_len = saved_len;
        e->touched = saved_touched;
    }
    return placed;
}

static int put_scalar_inner(vtp_engine *e, uint32_t cp) {
    const uint32_t cols = e->cols;
    const int clustering = (e->limits.uni & VTP_UNI_CLUSTERING) != 0;
    uint32_t cl[VTP_EXT_TEXT + 2], n = 1;
    cl[0] = cp;
    int had_lead = 0;
    if (e->lead_len) {
        /* A held prepend: the scalar joins it, or the prepend is dropped. */
        uint32_t pre[VTP_EXT_TEXT + 1], pn = 0;
        for (uint32_t i = 0; i < e->lead_len;) {
            uint32_t c;
            const int len = e->lead[i] < 0x80 ? (c = e->lead[i], 1) : utf8_scan(e->lead + i, e->lead_len - i, &c);
            if (len <= 0)
                return PUT_BLOCKED;
            pre[pn++] = c;
            i += (uint32_t)len;
        }
        if (uni_joins(pre, pn, cp, 1)) {
            if (!(pn + 1 <= e->limits.max_grapheme)) {
                e->lead_len = 0;
                e->touched |= 1u;
                return PUT_OK;
            }
            memcpy(cl, pre, pn * sizeof *pre);
            cl[pn] = cp;
            n = pn + 1;
        }
        had_lead = 1;
    }
    {
        uint32_t len = 0;
        for (uint32_t i = 0; i < n; i++)
            len += utf8_len(cl[i]);
        if (len > VTP_EXT_TEXT || n > VTP_EXT_TEXT)
            return PUT_BLOCKED;
    }
    if (had_lead) {
        e->lead_len = 0;
        e->touched |= 1u;
    }
    if (clustering && ugcb(cl[n - 1]) == 7) {
        lead_set(e, cl, n);
        e->touched |= 1u;
        e->anchor_row = e->rows;
        return PUT_OK;
    }
    if (n == 1 && e->anchor_row < e->rows) {
        vtp_row *ar = e->view[slot_of(e, e->anchor_row)];
        const uint32_t role = cell_role(ar, e->anchor_col);
        uint32_t acl[VTP_EXT_TEXT + 1], an = 0;
        if (role > VTP_ROLE_WIDE || cell_scalars(ar, e->anchor_col, acl, &an) < 0)
            return PUT_BLOCKED;
        if (uni_joins(acl, an, cp, clustering)) {
            if (!(an + 1 <= e->limits.max_grapheme))
                return PUT_OK; /* the scalar is dropped */
            const uint32_t old_width = role == VTP_ROLE_WIDE ? 2u : 1u;
            uint8_t text[VTP_EXT_TEXT + 4];
            uint32_t len = 0;
            for (uint32_t i = 0; i < an; i++)
                len += utf8_put(text + len, acl[i]);
            len += utf8_put(text + len, cp);
            if (len > VTP_EXT_TEXT || an + 1 > VTP_EXT_TEXT)
                return PUT_BLOCKED;
            acl[an] = cp;
            const uint32_t span = clustering ? uni_width(acl, an + 1, e->limits.uni) : old_width;
            if (span != old_width) {
                if (span > old_width && cols < span)
                    return PUT_OK; /* the scalar is dropped */
                if (span == 0)
                    return PUT_BLOCKED;
                return replace_cell(e, acl, an + 1, span, old_width);
            }
            vtp_row *w = writable(e, e->anchor_row);
            if (w == NULL)
                return PUT_FAIL;
            uint32_t word;
            memcpy(&word, w->cells + (size_t)e->anchor_col * VTP_COLUMN, 4);
            word |= EXTRA;
            memcpy(w->cells + (size_t)e->anchor_col * VTP_COLUMN, &word, 4);
            if (ext_set(w, e->anchor_col, text, len) < 0) {
                e->failed = 1;
                return PUT_FAIL;
            }
            note_text(e, w, VTP_ROW_UNI | VTP_ROW_WIDE);
            if (!(e->options & VTP_OPT_KEEP_LAST)) {
                e->last = -3;
                memcpy(e->last_u8, text, len);
                e->last_len = len;
            }
            BUMP(e, joins, 1);
            e->changed = 1;
            return PUT_OK;
        }
    }
    uint32_t span = n == 1 ? ucolumns(uprop(cl[0]), e->limits.uni) : uni_width(cl, n, e->limits.uni);
    if (!clustering && ugcb(cl[0]) == 6)
        span = 1;
    if (span == 0) {
        e->anchor_row = e->rows;
        return PUT_OK;
    }
    if (span > cols) {
        cl[0] = 0xfffd;
        n = 1;
        span = 1;
    }
    return place_cluster(e, cl, n, span, e->pen, 0, (e->options & VTP_OPT_PROTECT) ? PROTECTED : 0, e->link);
}

static void clear_last(vtp_engine *e) {
    if (!(e->options & VTP_OPT_KEEP_LAST))
        e->last = 0;
}

static inline int origin_on(const vtp_engine *e) { return (e->options & VTP_OPT_ORIGIN) != 0; }
static inline int64_t origin_top(const vtp_engine *e) { return origin_on(e) ? (int64_t)e->top : 0; }

/* Relative vertical moves stay inside the margins when the cursor starts there. */
static inline int64_t region_y(const vtp_engine *e, int64_t y) {
    if (e->y >= e->top && e->y <= e->bottom)
        return y > (int64_t)e->bottom ? (int64_t)e->bottom : y < (int64_t)e->top ? (int64_t)e->top : y;
    return y;
}

static void goto_xy(vtp_engine *e, int64_t y, int64_t x) {
    if (y < 0)
        y = 0;
    else if (y > (int64_t)e->rows - 1)
        y = (int64_t)e->rows - 1;
    if (x < 0)
        x = 0;
    else if (x > (int64_t)e->cols - 1)
        x = (int64_t)e->cols - 1;
    e->y = (uint32_t)y;
    e->x = (uint32_t)x;
    e->anchor_row = e->rows;
    e->pending = 0;
    e->touched |= 1u, e->lead_len = 0;
}

/* Erase cells [start, stop) of one row with the pen's background, as Grid.erase does when the
 * viewport holds no wide cells. ECH never unwraps the row above; ED and EL do when they reach the
 * left edge and the right edge together. */
static int erase_cells(vtp_engine *e, uint32_t y, uint32_t start, uint32_t stop, int ech) {
    if (start >= stop)
        return 0;
    const int sel = e->erase_sel;
    if (e->erase_dry) {
        /* Python widens an erase that cuts a wide glyph and repairs spacers: not the engine's. */
        const vtp_row *row = e->view[slot_of(e, y)];
        if (sel && (row->flags & VTP_ROW_WIDE))
            e->erase_hit = 1; /* Grid.erase with protection also re-pairs wide halves and spacers */
        if ((row->flags & VTP_ROW_WIDE) &&
            ((start > 0 && cell_role(row, start) == VTP_ROLE_CONTINUATION) ||
             (stop < e->cols && cell_role(row, stop - 1) == VTP_ROLE_WIDE) ||
             (stop == e->cols && cell_role(row, e->cols - 1) == VTP_ROLE_SPACER)))
            e->erase_hit = 1;
        if (start == 0 && y > 0) {
            /* Grid._end_incoming replaces a spacer ending the row above, whatever the erase. */
            const vtp_row *above = e->view[slot_of(e, y - 1)];
            if (above->wrapped && cell_role(above, e->cols - 1) == VTP_ROLE_SPACER)
                e->erase_hit = 1;
        } else if (start == 0 && y == 0 && (e->options & VTP_OPT_SEVER_HISTORY) && e->hcount) {
            const vtp_hchunk *tail = e->hc[e->hc_head + e->hc_len - 1];
            const vtp_row *last = tail->rows[tail->n - 1];
            if (last->wrapped && cell_role(last, e->cols - 1) == VTP_ROLE_SPACER)
                e->erase_hit = 1;
        }
        return 0;
    }
    /* Grid.erase unwraps the row above only when the erase starts at an unprotected first cell. */
    const int head_kept = sel && (cell_word(e->view[slot_of(e, y)], 0) & PROTECTED);
    if (head_kept) {
        /* nothing unwraps */
    } else if (start == 0 && stop == e->cols && y > 0 && !ech) {
        if (e->view[slot_of(e, y - 1)]->wrapped) {
            vtp_row *above = writable(e, y - 1);
            if (above == NULL)
                return -1;
            above->wrapped = 0;
            e->changed = 1;
        }
    } else if (start == 0 && y == 0 && !ech && (e->options & VTP_OPT_SEVER_HISTORY) &&
               (stop == e->cols || e->erase_ed)) {
        /* Grid.erase at the top row: the last archived row stops flowing into this one. */
        if (hist_unwrap_last(e) < 0)
            return -1;
    }
    vtp_row *r = writable(e, y);
    if (r == NULL)
        return -1;
    if (sel) {
        if (e->pen_bg != 0)
            fill_gap(r, stop);
        const uint32_t hi = stop < r->occ ? stop : r->occ;
        for (uint32_t i = start; i < hi; i++) {
            uint8_t *dst = r->cells + (size_t)i * VTP_COLUMN;
            uint32_t word;
            memcpy(&word, dst, 4);
            if (word & PROTECTED)
                continue;
            if (r->ext != NULL)
                ext_clear(r, i, i + 1);
            put_u32(dst, 0);
            put_u32(dst + 4, e->pen_bg);
            put_i64(dst + 8, 0);
        }
        if (stop == e->cols) {
            int kept = 0; /* the row stays wrapped while any cell of it is still protected */
            for (uint32_t i = 0; i < r->occ && !kept; i++) {
                uint32_t word;
                memcpy(&word, r->cells + (size_t)i * VTP_COLUMN, 4);
                kept = (word & PROTECTED) != 0;
            }
            if (!kept)
                r->wrapped = 0;
        }
        e->changed = 1;
        return 0;
    }
    if (r->ext != NULL)
        ext_clear(r, start, stop);
    if (e->pen_bg != 0) {
        fill_gap(r, start);
        uint8_t *dst = r->cells + (size_t)start * VTP_COLUMN;
        for (uint32_t i = start; i < stop; i++, dst += VTP_COLUMN) {
            put_u32(dst, 0);
            put_u32(dst + 4, e->pen_bg);
            put_i64(dst + 8, 0);
        }
        if (stop > r->occ)
            r->occ = stop;
    } else {
        const uint32_t hi = stop < r->occ ? stop : r->occ;
        if (start < hi)
            memset(r->cells + (size_t)start * VTP_COLUMN, 0, (size_t)(hi - start) * VTP_COLUMN);
    }
    if (stop == e->cols)
        r->wrapped = 0;
    e->changed = 1;
    return 0;
}

/* ---- styles in motion ------------------------------------------------------------------ */

struct params {
    int32_t v[MAX_VALUES];
    uint8_t gstart[MAX_VALUES];
    uint8_t glen[MAX_VALUES];
    uint32_t nv, ng;
};

static inline int32_t group_first(const struct params *p, uint32_t g) { return p->v[p->gstart[g]]; }

/* Params.get: the first scalar of a group, or the default for zero and omission. */
static inline int64_t param_get(const struct params *p, uint32_t g, int64_t dflt) {
    if (g >= p->ng)
        return dflt;
    const int32_t first = group_first(p, g);
    return first > 0 ? first : dflt;
}

enum { PARSE_OK = 0, PARSE_SHAPE, PARSE_LONG };

static int parse_params(const uint8_t *h, size_t n, int colon_ok, struct params *P) {
    P->nv = P->ng = 0;
    P->gstart[0] = 0;
    P->glen[0] = 0;
    int64_t cur = -1;
    uint32_t sig = 0, seps = 0;
    for (size_t i = 0; i <= n; i++) {
        const uint8_t c = i < n ? h[i] : ';';
        if (c >= '0' && c <= '9') {
            if (cur < 0)
                cur = 0;
            cur = cur * 10 + (c - '0');
            if (cur != 0 && ++sig > 9)
                return PARSE_LONG;
            continue;
        }
        if (c == ':' && !colon_ok)
            return PARSE_SHAPE;
        if (c != ':' && c != ';')
            return PARSE_SHAPE;
        if (i < n && ++seps > 31)
            return PARSE_LONG;
        P->v[P->nv++] = (int32_t)cur;
        P->glen[P->ng]++;
        if (c == ';' || i == n) {
            P->ng++;
            if (i < n) {
                P->gstart[P->ng] = (uint8_t)P->nv;
                P->glen[P->ng] = 0;
            }
        }
        cur = -1;
        sig = 0;
    }
    return PARSE_OK;
}

static uint32_t sgr_color(const struct params *P, const int32_t *vals, uint32_t nvals, int *ok) {
    (void)P;
    *ok = 0;
    if (nvals >= 2 && vals[0] == 5 && vals[1] >= 0 && vals[1] <= 255) {
        *ok = 1;
        return COLOR(2, vals[1]);
    }
    if (vals[0] == 2 && nvals >= 4) {
        const uint32_t start = nvals == 4 ? 1 : 2;
        const int32_t r = vals[start], g = vals[start + 1], b = vals[start + 2];
        if (r >= 0 && g >= 0 && b >= 0 && r <= 255 && g <= 255 && b <= 255) {
            *ok = 1;
            return COLOR(3, (r << 16) | (g << 8) | b);
        }
    }
    return 0;
}

/* Port of style.sgr over grouped parameters; -1 is an omitted slot. */
static void sgr_apply(vtp_style *s, const struct params *P) {
    uint32_t i = 0;
    while (i < P->ng) {
        const uint32_t g = i;
        const int32_t first = group_first(P, g);
        const int32_t n = first < 0 ? 0 : first;
        const uint32_t glen = P->glen[g];
        i++;
        if (glen > 1) {
            if (n == 4) {
                if (glen == 2 && P->v[P->gstart[g] + 1] >= 0) {
                    const int32_t variant = P->v[P->gstart[g] + 1];
                    s->attrs = (s->attrs & ~ATTR_UNDERLINE) |
                               (uint32_t)(variant >= 0 && variant <= 5 ? variant : 1);
                }
                continue;
            }
            if (n != 38 && n != 48 && n != 58)
                continue;
        }
        if (n == 0) {
            memset(s, 0, sizeof *s);
        } else if (n == 4 || n == 21 || n == 24) {
            s->attrs = (s->attrs & ~ATTR_UNDERLINE) | (n == 4 ? 1u : n == 21 ? 2u : 0u);
        } else if (n == 22) {
            s->attrs &= ~(ATTR_BOLD | ATTR_DIM);
        } else if (n == 1 || n == 2 || n == 3 || n == 5 || n == 6 || n == 7 || n == 8 || n == 9 ||
                   n == 53 || n == 23 || n == 25 || n == 27 || n == 28 || n == 29 || n == 55) {
            uint32_t bit = 0;
            switch (n) {
            case 1: case 22: bit = ATTR_BOLD; break;
            case 2: bit = ATTR_DIM; break;
            case 3: case 23: bit = ATTR_ITALIC; break;
            case 5: case 6: case 25: bit = ATTR_BLINK; break;
            case 7: case 27: bit = ATTR_REVERSE; break;
            case 8: case 28: bit = ATTR_CONCEAL; break;
            case 9: case 29: bit = ATTR_STRIKE; break;
            default: bit = ATTR_OVERLINE; break;
            }
            if (n < 10 || n == 53)
                s->attrs |= bit;
            else
                s->attrs &= ~bit;
        } else if (n == 39 || n == 49 || n == 59) {
            *(n == 39 ? &s->fg : n == 49 ? &s->bg : &s->underline_color) = 0;
        } else if ((n >= 30 && n <= 37) || (n >= 90 && n <= 97) || (n >= 40 && n <= 47) ||
                   (n >= 100 && n <= 107)) {
            const int fg = (n >= 30 && n <= 37) || (n >= 90 && n <= 97);
            const int32_t base = n - (fg ? 30 : 40);
            const int32_t index = base < 8 ? base : base - 52;
            *(fg ? &s->fg : &s->bg) = COLOR(1, index);
        } else if (n == 38 || n == 48 || n == 58) {
            int32_t vals[MAX_VALUES];
            uint32_t nvals = 0;
            if (glen > 1) {
                for (uint32_t k = 1; k < glen; k++)
                    vals[nvals++] = P->v[P->gstart[g] + k];
            } else {
                if (i == P->ng)
                    continue;
                const int32_t mode = group_first(P, i);
                i++;
                const int32_t m = mode < 0 ? 0 : mode;
                const uint32_t components = m == 2 ? 3 : m == 5 ? 1 : 0;
                if (components == 0 || i + components > P->ng)
                    continue;
                vals[nvals++] = mode;
                for (uint32_t k = 0; k < components; k++) {
                    const int32_t v = group_first(P, i + k);
                    vals[nvals++] = v < 0 ? 0 : v;
                }
                i += components;
            }
            int ok;
            const uint32_t color = sgr_color(P, vals, nvals, &ok);
            if (ok)
                *(n == 38 ? &s->fg : n == 48 ? &s->bg : &s->underline_color) = color;
        }
    }
}

/* Set the pen and the id of the style that keeps only its background; -1 when the table is full. */
static int pen_set(vtp_engine *e, const vtp_style *s) {
    const uint32_t before = e->styles->count;
    const int32_t id = styles_intern(e->styles, s);
    if (id < 0)
        return -1;
    int32_t bg = 0;
    if (s->bg != 0) {
        vtp_style only = {0, s->bg, 0, 0};
        bg = styles_intern(e->styles, &only);
        if (bg < 0)
            return -1;
    }
    if (e->styles->count != before)
        BUMP(e, styles_interned, e->styles->count - before);
    e->pen = (uint32_t)id;
    e->pen_bg = (uint32_t)bg;
    return 0;
}

/* ---- control sequences ----------------------------------------------------------------- */

static void do_erase(vtp_engine *e, int display, int64_t mode) {
    const int phantom = e->pending && (e->options & VTP_OPT_PHANTOM_COLUMN);
    if (mode < 0 || mode > 2 || (!display && mode == 0 && phantom))
        return;
    const uint32_t rows = e->rows, cols = e->cols;
    e->erase_ed = display != 0;
    if (mode == 0) {
        if (!phantom)
            erase_cells(e, e->y, e->x, cols, 0);
        if (display)
            for (uint32_t y = e->y + 1; y < rows; y++)
                erase_cells(e, y, 0, cols, 0);
    } else if (mode == 1) {
        if (display)
            for (uint32_t y = 0; y < e->y; y++)
                erase_cells(e, y, 0, cols, 0);
        erase_cells(e, e->y, 0, phantom ? cols : e->x + 1, 0);
    } else if (display) {
        for (uint32_t y = 0; y < rows; y++)
            erase_cells(e, y, 0, cols, 0);
    } else {
        erase_cells(e, e->y, 0, cols, 0);
    }
    e->erase_ed = 0;
    if (e->erase_dry)
        return;
    e->pending = phantom != 0;
    e->anchor_row = e->rows;
}

/* DECSC / SCOSC and DECRC / SCORC (ESC 7, ESC 8, CSI s, CSI u): Terminal._save and _restore for
 * the state the engine owns. A restore the engine cannot match (autowrap changed since the save,
 * nothing saved natively or loaded as restorable) is the host's. */
static void cursor_save(vtp_engine *e) {
    if (!e->sv_native) {
        e->sv_touched = (int)(e->touched & 1u);
        e->sv_scrolled = e->scr_seen;
    }
    e->sv_y = e->y;
    e->sv_x = e->x;
    e->sv_pending = e->pending;
    e->sv_wrap = !(e->options & VTP_OPT_NOWRAP);
    e->sv_protect = (e->options & VTP_OPT_PROTECT) != 0;
    e->sv_origin = origin_on(e);
    e->sv_style = *style_slot(e->styles, e->pen);
    if (e->sv_link != e->link) {
        link_unref(e->sv_link);
        e->sv_link = link_ref(e->link);
    }
    e->sv_valid = e->sv_native = 1;
}

static uint32_t cursor_restore(vtp_engine *e) {
    if (!e->sv_valid || e->sv_wrap != !(e->options & VTP_OPT_NOWRAP) || e->sv_origin != origin_on(e))
        return VTP_STOP_ESC;
    vtp_style s = e->sv_style;
    if (pen_set(e, &s) < 0 && (styles_rollover(e) < 0 || pen_set(e, &s) < 0))
        return VTP_STOP_STYLE_FULL;
    goto_xy(e, e->sv_y, e->sv_x);
    e->pending = e->sv_pending && !(e->options & VTP_OPT_PHANTOM_COLUMN);
    if (e->sv_protect)
        e->options |= VTP_OPT_PROTECT;
    else
        e->options &= ~VTP_OPT_PROTECT;
    if (e->link != e->sv_link) {
        link_unref(e->link);
        e->link = link_ref(e->sv_link);
    }
    return 0;
}

void vtp_saved_load(vtp_engine *e, int valid, uint32_t y, uint32_t x, uint32_t pending, int wrap,
                    const vtp_style *style, const vtp_link_desc *link, int protect, int origin) {
    e->sv_valid = valid != 0;
    e->sv_protect = protect != 0;
    e->sv_origin = origin != 0;
    e->sv_native = 0;
    link_unref(e->sv_link);
    e->sv_link = NULL;
    if (valid) {
        e->sv_y = y;
        e->sv_x = x;
        e->sv_pending = pending != 0;
        e->sv_wrap = wrap != 0;
        e->sv_style = *style;
        if (link != NULL && (e->sv_link = link_new(e, link)) == NULL)
            e->sv_valid = 0; /* the host's slot stands: ESC 8 stops for it */
    }
}

int vtp_link_set(vtp_engine *e, const vtp_link_desc *link) {
    struct vtp_link *made = link != NULL ? link_new(e, link) : NULL;
    link_unref(e->link);
    e->link = made;
    return link != NULL && made == NULL ? -1 : 0;
}

void *vtp_link_get(const vtp_engine *e) { return e->link != NULL ? e->link->obj : NULL; }

/* The cursor the engine saved itself since load, or zero when the host's slot stands. */
int vtp_saved_get(const vtp_engine *e, uint32_t *y, uint32_t *x, uint32_t *pending, int *wrap,
                  vtp_style *style, int *touched_first, void **link, int *protect, int *origin) {
    if (!e->sv_native)
        return 0;
    *protect = e->sv_protect;
    *origin = e->sv_origin;
    *touched_first = e->sv_touched | (e->sv_scrolled << 1);
    *y = e->sv_y;
    *x = e->sv_x;
    *pending = e->sv_pending;
    *wrap = e->sv_wrap;
    *style = e->sv_style;
    *link = e->sv_link != NULL ? e->sv_link->obj : NULL;
    return 1;
}

/* Apply one complete CSI without prefix or intermediates. Returns 0, or the stop reason that
 * hands it to the host; a refused sequence changes nothing. */
/* CSI ? n h or l with one decimal parameter: a mode the host owns is delivered as a token after the
 * engine has applied what it must itself (autowrap). Anything else stops at the sequence. */
static uint32_t private_mode(vtp_engine *e, const uint8_t *h, size_t hlen, uint8_t final) {
    if ((final != 'h' && final != 'l') || hlen == 0 || hlen > 4)
        return VTP_STOP_CSI_SHAPE;
    uint32_t mode = 0;
    for (size_t i = 0; i < hlen; i++) {
        if (h[i] < '0' || h[i] > '9')
            return VTP_STOP_CSI_SHAPE;
        mode = mode * 10 + (uint32_t)(h[i] - '0');
    }
    const int owned = mode == 2026 ? e->own_sync : mode < 2048u && (e->own[mode >> 3] & (1u << (mode & 7u)));
    if (!owned)
        return VTP_STOP_CSI_SHAPE;
    if (mode == 7) {
        if (final == 'l')
            e->options |= VTP_OPT_NOWRAP;
        else
            e->options &= ~VTP_OPT_NOWRAP;
    }
    if (mode == 6) {
        /* Terminal._mode: the flag, then Grid.goto to the margin's corner (the left margin is column 0). */
        if (final == 'h')
            e->options |= VTP_OPT_ORIGIN;
        else
            e->options &= ~VTP_OPT_ORIGIN;
        goto_xy(e, final == 'h' ? (int64_t)e->top : 0, 0);
    }
    clear_last(e); /* like every other CSI, the sequence ends a repeatable graphic */
    BUMP(e, csi_applied, 1);
    e->tok_code = VTP_TOKEN_MODE_BASE + mode * 2u + (final == 'h');
    e->tok_term = 0;
    e->tok_at = 0;
    e->tok_len = 0;
    return VTP_STOP_TOKEN;
}

/* CSI ? Ps J and CSI ? Ps K: Grid.erase with protection. */
static uint32_t selective_erase(vtp_engine *e, const uint8_t *h, size_t hlen, uint8_t final) {
    struct params P;
    const int rc = parse_params(h, hlen, 0, &P);
    if (rc == PARSE_SHAPE)
        return VTP_STOP_CSI_SHAPE;
    if (rc == PARSE_LONG)
        return VTP_STOP_CSI_LONG;
    const int64_t zero = param_get(&P, 0, 0);
    e->erase_sel = 1;
    if (e->wide_seen) {
        e->erase_dry = 1;
        e->erase_hit = 0;
        do_erase(e, final == 'J', zero);
        e->erase_dry = 0;
        if (e->erase_hit) {
            e->erase_sel = 0;
            return VTP_STOP_UNICODE;
        }
    }
    do_erase(e, final == 'J', zero);
    e->erase_sel = 0;
    BUMP(e, erase_applied, 1);
    clear_last(e);
    BUMP(e, csi_applied, 1);
    return 0;
}

/* CSI Ps h and CSI Ps l, no prefix: only ANSI modes 4 and 20 mean anything; every other number is
 * ignored as Terminal._csi ignores it. Mode 20 is applied here and delivered as a token. Mode 4
 * (insert) is not the engine's: a set stops the feed, and a reset only reaches the host's mode set. */
static uint32_t ansi_mode(vtp_engine *e, const uint8_t *h, size_t hlen, uint8_t final) {
    struct params P;
    const int rc = parse_params(h, hlen, 0, &P);
    if (rc == PARSE_SHAPE)
        return VTP_STOP_CSI_SHAPE;
    if (rc == PARSE_LONG)
        return VTP_STOP_CSI_LONG;
    int64_t mode = 0;
    uint32_t hits = 0;
    for (uint32_t g = 0; g < P.ng; g++) {
        const int32_t v = group_first(&P, g);
        const int64_t m = v > 0 ? v : 0;
        if ((m == 4 || m == 20) && (e->own[(VTP_OWN_ANSI + (uint32_t)m) >> 3] & (1u << ((VTP_OWN_ANSI + (uint32_t)m) & 7u)))) {
            hits++;
            mode = m;
        }
    }
    if (hits > 1 || (hits == 1 && mode == 4 && final == 'h'))
        return VTP_STOP_CSI_SHAPE;
    clear_last(e);
    BUMP(e, csi_applied, 1);
    if (hits == 0)
        return 0;
    if (mode == 20) {
        if (final == 'h')
            e->options |= VTP_OPT_CR_ON_LF;
        else
            e->options &= ~VTP_OPT_CR_ON_LF;
    }
    e->tok_code = VTP_TOKEN_ANSI_BASE + (uint32_t)mode * 2u + (final == 'h');
    e->tok_term = 0;
    e->tok_at = 0;
    e->tok_len = 0;
    return VTP_STOP_TOKEN;
}

static uint32_t csi_dispatch(vtp_engine *e, const uint8_t *h, size_t hlen, uint8_t final) {
    if (hlen >= 1 && h[0] == '?') {
        if (final == 'J' || final == 'K')
            return selective_erase(e, h + 1, hlen - 1, final);
        return private_mode(e, h + 1, hlen - 1, final);
    }
    if (hlen >= 1 && h[hlen - 1] == '"') {
        if (final != 'q')
            return VTP_STOP_CSI_SHAPE;
        /* DECSCA: the first parameter picks protection; one is on, anything else off. */
        struct params D;
        const int dr = parse_params(h, hlen - 1, 0, &D);
        if (dr == PARSE_SHAPE)
            return VTP_STOP_CSI_SHAPE;
        if (dr == PARSE_LONG)
            return VTP_STOP_CSI_LONG;
        if (param_get(&D, 0, 0) == 1)
            e->options |= VTP_OPT_PROTECT;
        else
            e->options &= ~VTP_OPT_PROTECT;
        clear_last(e);
        BUMP(e, csi_applied, 1);
        return 0;
    }
    if ((final == 'h' || final == 'l') && !(hlen >= 1 && (h[0] < '0' || h[0] > '9') && h[0] != ';'))
        return ansi_mode(e, h, hlen, final);
    struct params P;
    const int rc = parse_params(h, hlen, final == 'm', &P);
    if (rc == PARSE_SHAPE)
        return VTP_STOP_CSI_SHAPE;
    if (rc == PARSE_LONG)
        return VTP_STOP_CSI_LONG;
    const int64_t n = param_get(&P, 0, 1);
    const int64_t zero = param_get(&P, 0, 0);
    const int64_t rows = e->rows, cols = e->cols;
    switch (final) {
    case 'm': {
        vtp_style s = *style_slot(e->styles, e->pen);
        sgr_apply(&s, &P);
        if (pen_set(e, &s) < 0 && (styles_rollover(e) < 0 || pen_set(e, &s) < 0))
            return VTP_STOP_STYLE_FULL;
        BUMP(e, sgr_applied, 1);
        break;
    }
    case 's':
        if (hlen != 0)
            return VTP_STOP_CSI_FINAL;
        cursor_save(e);
        break;
    case 'u': {
        if (hlen != 0)
            return VTP_STOP_CSI_FINAL;
        const uint32_t reason = cursor_restore(e);
        if (reason != 0)
            return reason == VTP_STOP_ESC ? VTP_STOP_CSI_FINAL : reason;
        break;
    }
    case 'H':
    case 'f': {
        /* Origin mode counts rows from the top margin and stops at the bottom one. */
        const int64_t y = n - 1 + origin_top(e);
        goto_xy(e, origin_on(e) && y > (int64_t)e->bottom ? (int64_t)e->bottom : y, param_get(&P, 1, 1) - 1);
        BUMP(e, cursor_applied, 1);
        break;
    }
    case 'G':
    case '`':
        goto_xy(e, e->y, n - 1);
        BUMP(e, cursor_applied, 1);
        break;
    case 'd': {
        const int keep = e->pending && (e->options & VTP_OPT_PHANTOM_COLUMN);
        const int64_t y = n - 1 + origin_top(e);
        goto_xy(e, origin_on(e) && y > (int64_t)e->bottom ? (int64_t)e->bottom : y, e->x);
        e->pending = keep;
        BUMP(e, cursor_applied, 1);
        break;
    }
    case 'A':
        goto_xy(e, region_y(e, (int64_t)e->y - n), e->x);
        BUMP(e, cursor_applied, 1);
        break;
    case 'B':
        goto_xy(e, region_y(e, (int64_t)e->y + n), e->x);
        BUMP(e, cursor_applied, 1);
        break;
    case 'e':
        if (e->options & VTP_OPT_NO_HPR_VPR)
            return VTP_STOP_CSI_FINAL;
        /* VPR moves freely unless origin mode keeps it inside the margins. */
        goto_xy(e, origin_on(e) ? region_y(e, (int64_t)e->y + n) : (int64_t)e->y + n, e->x);
        BUMP(e, cursor_applied, 1);
        break;
    case 'E':
        goto_xy(e, region_y(e, (int64_t)e->y + n), 0);
        BUMP(e, cursor_applied, 1);
        break;
    case 'F':
        goto_xy(e, region_y(e, (int64_t)e->y - n), 0);
        BUMP(e, cursor_applied, 1);
        break;
    case 'r': {
        /* DECSTBM: a region of at least two rows sets the margins and homes the cursor; any other is ignored. */
        const int64_t top = n - 1 < rows - 1 ? n - 1 : rows - 1;
        int64_t bottom = param_get(&P, 1, rows) - 1;
        if (bottom > rows - 1)
            bottom = rows - 1;
        if (top >= 0 && top < bottom) {
            e->top = (uint32_t)top;
            e->bottom = (uint32_t)bottom;
            goto_xy(e, origin_on(e) ? top : 0, 0);
        }
        BUMP(e, cursor_applied, 1);
        break;
    }
    case 'C':
    case 'a':
        if (final == 'a' && (e->options & VTP_OPT_NO_HPR_VPR))
            return VTP_STOP_CSI_FINAL;
        goto_xy(e, e->y, (int64_t)e->x + n);
        BUMP(e, cursor_applied, 1);
        break;
    case 'D': {
        int64_t count = n;
        if (e->pending && reverse_wrap(e))
            count--;
        goto_xy(e, e->y, (int64_t)e->x - count);
        BUMP(e, cursor_applied, 1);
        break;
    }
    case 'J':
    case 'K': {
        if (final == 'J' && (zero == 3 || zero == 22))
            return VTP_STOP_ERASE_MODE;
        if (final == 'J' && (e->options & VTP_OPT_ERASE_TO_HISTORY) && !(e->options & VTP_OPT_NEGATIVE) &&
            (zero == 2 || (zero == 0 && e->y == 0 && e->x == 0 &&
                           !(e->pending && (e->options & VTP_OPT_PHANTOM_COLUMN)))))
            return VTP_STOP_ERASE_MODE;
        if (e->wide_seen) {
            e->erase_dry = 1;
            e->erase_hit = 0;
            do_erase(e, final == 'J', zero);
            e->erase_dry = 0;
            if (e->erase_hit)
                return VTP_STOP_UNICODE;
        }
        do_erase(e, final == 'J', zero);
        BUMP(e, erase_applied, 1);
        break;
    }
    case 'X': {
        const int phantom = e->pending && (e->options & VTP_OPT_PHANTOM_COLUMN);
        if (!phantom) {
            const int64_t count = n < cols - (int64_t)e->x ? n : cols - (int64_t)e->x;
            if (e->wide_seen) {
                e->erase_dry = 1;
                e->erase_hit = 0;
                erase_cells(e, e->y, e->x, e->x + (uint32_t)count, 1);
                e->erase_dry = 0;
                if (e->erase_hit)
                    return VTP_STOP_UNICODE;
            }
            erase_cells(e, e->y, e->x, e->x + (uint32_t)count, 1);
            e->pending = 0;
            e->anchor_row = e->rows;
        }
        BUMP(e, erase_applied, 1);
        break;
    }
    case 'n':
        /* DSR 5 and 6 only ask for a reply: the host answers from the cursor, the picture stays. */
        if (zero != 5 && zero != 6)
            return VTP_STOP_CSI_FINAL;
        clear_last(e);
        BUMP(e, csi_applied, 1);
        e->tok_code = VTP_TOKEN_DSR_BASE + (uint32_t)zero;
        e->tok_term = 0;
        e->tok_at = 0;
        e->tok_len = 0;
        return VTP_STOP_TOKEN;
    case 'b': {
        if (e->options & VTP_OPT_REP_NO_WRAP)
            return VTP_STOP_CSI_FINAL;
        if (e->lead_len != 0)
            return VTP_STOP_UNICODE; /* the first repetition may complete a cluster */
        if (e->last == -2 || e->last == -3 || e->last > 127)
            return VTP_STOP_LAST_OPAQUE;
        if (e->last > 0 && e->wide_seen)
            return VTP_STOP_UNICODE; /* a repeat could cut a wide glyph in any row it reaches */
        if (e->last > 0) {
            const int64_t cap = e->limits.max_repeat;
            const int64_t count = n < cap ? n : cap;
            if (count > 0 && put_repeat(e, (uint8_t)e->last, (uint32_t)count) < 0)
                return VTP_STOP_CONTROL;
            BUMP(e, rep_cells, (uint64_t)(count > 0 ? count : 0));
        }
        BUMP(e, rep_applied, 1);
        BUMP(e, csi_applied, 1);
        (void)rows;
        return 0; /* REP keeps the last graphic whatever the profile */
    }
    default:
        return VTP_STOP_CSI_FINAL;
    }
    clear_last(e);
    BUMP(e, csi_applied, 1);
    return 0;
}

/* ---- sequence state machine ------------------------------------------------------------- */

static int seq_append(vtp_engine *e, struct vtp_seq *q, const uint8_t *data, size_t n) {
    if (q->len + n > q->cap) {
        size_t cap = q->cap ? q->cap : 256;
        while (cap < q->len + n)
            cap *= 2;
        uint8_t *grown = realloc(q->buf, cap);
        if (grown == NULL) {
            e->failed = 1;
            return -1;
        }
        q->buf = grown;
        q->cap = cap;
    }
    memcpy(q->buf + q->len, data, n);
    q->len += n;
    return 0;
}

static void seq_clear(struct vtp_seq *q) {
    q->kind = SQ_NONE;
    q->cls = CLS_UNDECIDED;
    q->len = 0;
    q->head = 0;
    q->stored = 0;
    q->esc = 0;
    q->from_prev = 0;
    q->pre_len = 0;
    if (q->cap > (1u << 20)) {
        free(q->buf);
        q->buf = NULL;
        q->cap = 0;
    }
}

/* Give the sequence back to the host: a sequence begun in this call resumes at its ESC; one begun in
 * an earlier call keeps its earlier bytes as pending and resumes at the start of this call. */
static int seq_handback(vtp_engine *e, uint32_t reason, size_t *at) {
    struct vtp_seq *q = &e->seq;
    if (q->from_prev) {
        q->len = q->pre_len;
        *at = 0;
    } else {
        *at = q->begin;
        e->last_start = q->saved_start;
        seq_clear(q);
    }
    e->stop = reason;
    return RUN_HANDBACK;
}

static inline int is_special(uint32_t kind, uint8_t c) {
    if (c == 27 || c == 24 || c == 26)
        return 1;
    if (c == 7)
        return kind == SQ_OSC;
    if (c == 127)
        return kind == SQ_DCS;
    return 0;
}

#define OSC_HEAD_MAX 40u

/* Which OSC codes have an effect the host owns, from Terminal._osc. */
static int osc_class(const uint8_t *s, size_t n, int32_t *code_out) {
    int32_t code = -1;
    if (n > 0) {
        size_t i = 0;
        while (i < n && s[i] == '0')
            i++;
        const size_t digits = n - i;
        int all = 1;
        for (size_t k = 0; k < n; k++)
            if (s[k] < '0' || s[k] > '9')
                all = 0;
        if (all && digits <= 5) {
            int64_t v = 0;
            for (size_t k = i; k < n; k++)
                v = v * 10 + (s[k] - '0');
            code = v <= 65535 ? (int32_t)v : -1;
        }
    }
    *code_out = code;
    switch (code) {
    case 0: case 1: case 2: case 8:
        return CLS_TITLE; /* a token the host applies: titles, and hyperlinks (OSC 8) */
    case 4: case 7: case 9: case 10: case 11: case 12: case 52: case 99: case 104:
    case 110: case 111: case 112: case 133: case 633: case 777: case 1337: case 5522: case 7501:
        return 3; /* effect: the host owns it */
    default:
        return CLS_SKIP;
    }
}

static uint64_t string_budget(const vtp_engine *e, uint32_t kind) {
    return kind == SQ_OSC ? e->limits.max_osc : kind == SQ_DCS ? e->limits.max_dcs : e->limits.max_apc;
}

/* A string ended with BEL (1) or ESC \ (2). */
static int string_end(vtp_engine *e, struct vtp_seq *q, uint32_t terminator, size_t *at) {
    (void)at;
    clear_last(e);
    if (q->cls == CLS_TITLE) {
        e->tok_code = (uint32_t)q->code;
        e->tok_term = terminator;
        e->tok_at = q->value_at;
        e->tok_len = q->len - q->value_at - (q->esc ? 1 : 0);
        q->kind = SQ_NONE;
        q->esc = 0;
        q->from_prev = 0;
        BUMP(e, tokens, 1);
        return RUN_TOKEN;
    }
    BUMP(e, strings_skipped, 1);
    seq_clear(q);
    return RUN_DONE;
}

/* Decide a string's class from its code (OSC), its header (DCS) or its first byte (APC). */
static int run_string(vtp_engine *e, const uint8_t *p, size_t n, size_t *pat) {
    struct vtp_seq *q = &e->seq;
    size_t at = *pat;
    const uint64_t budget = string_budget(e, q->kind);
    for (;;) {
        if (q->esc) {
            if (at >= n) {
                *pat = at;
                return RUN_MORE;
            }
            if (p[at] != '\\') {
                *pat = at;
                return seq_handback(e, VTP_STOP_STRING_ESC, pat);
            }
            at++;
            *pat = at;
            return string_end(e, q, 2, pat);
        }
        if (at >= n) {
            *pat = at;
            return RUN_MORE;
        }
        if (q->kind == SQ_OSC && q->cls == CLS_UNDECIDED) {
            /* Collect the code up to the first ';' (or the end of the string). */
            const uint8_t c = p[at];
            if (c == ';' || is_special(SQ_OSC, c)) {
                const size_t code_len = q->len - q->head;
                int32_t code;
                const int cls = osc_class(q->buf + q->head, code_len, &code);
                q->code = code;
                if (cls == 3) {
                    *pat = at;
                    return seq_handback(e, VTP_STOP_OSC_HOST, pat);
                }
                q->cls = (uint32_t)cls;
                if (c == ';') {
                    if (q->stored + 1 > budget) {
                        *pat = at;
                        return seq_handback(e, VTP_STOP_STRING_LIMIT, pat);
                    }
                    if (seq_append(e, q, &c, 1) < 0) {
                        *pat = at;
                        return seq_handback(e, VTP_STOP_CONTROL, pat);
                    }
                    q->stored++;
                    at++;
                }
                q->value_at = q->len;
                continue;
            }
            if (q->len - q->head >= OSC_HEAD_MAX || q->stored + 1 > budget) {
                *pat = at;
                return seq_handback(e, q->stored + 1 > budget ? VTP_STOP_STRING_LIMIT : VTP_STOP_OSC_HOST,
                                    pat);
            }
            if (seq_append(e, q, &c, 1) < 0) {
                *pat = at;
                return seq_handback(e, VTP_STOP_CONTROL, pat);
            }
            q->stored++;
            at++;
            continue;
        }
        if (q->kind == SQ_APC && q->cls == CLS_UNDECIDED) {
            const uint8_t c = p[at];
            if (is_special(SQ_APC, c)) {
                q->cls = CLS_SKIP;
            } else if (c == 'G' && (e->options & VTP_OPT_TRACK_GRAPHICS)) {
                *pat = at;
                return seq_handback(e, VTP_STOP_APC_HOST, pat);
            } else {
                q->cls = CLS_SKIP;
            }
            continue;
        }
        if (q->kind == SQ_DCS && q->cls == CLS_UNDECIDED)
            q->cls = CLS_SKIP;

        /* Payload: run to the next byte that ends or cancels the string. */
        size_t j = at;
        while (j < n && !is_special(q->kind, p[j]))
            j++;
        if (j > at) {
            const size_t len = j - at;
            if (q->stored + len > budget) {
                *pat = at;
                return seq_handback(e, VTP_STOP_STRING_LIMIT, pat);
            }
            if (seq_append(e, q, p + at, len) < 0) {
                *pat = at;
                return seq_handback(e, VTP_STOP_CONTROL, pat);
            }
            q->stored += len;
            BUMP(e, string_bytes, len);
            at = j;
        }
        if (at >= n) {
            *pat = at;
            return RUN_MORE;
        }
        const uint8_t c = p[at];
        if (c == 27) {
            if (seq_append(e, q, &c, 1) < 0) {
                *pat = at;
                return seq_handback(e, VTP_STOP_CONTROL, pat);
            }
            q->esc = 1;
            at++;
        } else if (c == 24 || c == 26) {
            at++;
            *pat = at;
            seq_clear(q); /* cancelled: the parser returns to ground and nothing dispatches */
            return RUN_DONE;
        } else if (c == 7 && q->kind == SQ_OSC) {
            at++;
            *pat = at;
            return string_end(e, q, 1, pat);
        } else { /* DEL inside a DCS payload: kept for replay, dropped from the count */
            if (seq_append(e, q, &c, 1) < 0) {
                *pat = at;
                return seq_handback(e, VTP_STOP_CONTROL, pat);
            }
            at++;
        }
    }
}

static int run_dcs_header(vtp_engine *e, const uint8_t *p, size_t n, size_t *pat) {
    struct vtp_seq *q = &e->seq;
    size_t at = *pat;
    while (at < n) {
        const uint8_t c = p[at];
        if ((c >= '0' && c <= '9') || c == ';' || c == ':') {
            if (q->len - 2 >= 15) {
                *pat = at;
                return seq_handback(e, VTP_STOP_DCS_HOST, pat);
            }
            if (seq_append(e, q, &c, 1) < 0) {
                *pat = at;
                return seq_handback(e, VTP_STOP_CONTROL, pat);
            }
            at++;
            continue;
        }
        if (c >= 0x40 && c <= 0x7e) {
            if (c == 'q' || c == 't') {
                *pat = at;
                return seq_handback(e, VTP_STOP_DCS_HOST, pat);
            }
            if (seq_append(e, q, &c, 1) < 0) {
                *pat = at;
                return seq_handback(e, VTP_STOP_CONTROL, pat);
            }
            at++;
            q->kind = SQ_DCS;
            q->head = q->len;
            q->cls = CLS_UNDECIDED;
            *pat = at;
            return run_string(e, p, n, pat);
        }
        *pat = at;
        return seq_handback(e, VTP_STOP_DCS_HOST, pat);
    }
    *pat = at;
    return RUN_MORE;
}

static int seq_run(vtp_engine *e, const uint8_t *p, size_t n, size_t *pat) {
    struct vtp_seq *q = &e->seq;
    size_t at = *pat;
    for (;;) {
        switch (q->kind) {
        case SQ_ESC: {
            if (at >= n) {
                *pat = at;
                return RUN_MORE;
            }
            const uint8_t c = p[at];
            if (c == '7' || c == '8') {
                uint32_t reason = 0;
                if (c == '8')
                    reason = cursor_restore(e);
                if (reason != 0) {
                    *pat = at;
                    return seq_handback(e, reason, pat);
                }
                if (c == '7')
                    cursor_save(e);
                clear_last(e);
                e->changed = 1;
                at++;
                seq_clear(q);
                *pat = at;
                return RUN_DONE;
            }
            const uint32_t kind = c == '[' ? SQ_CSI
                                : c == ']' ? SQ_OSC
                                : c == 'P' ? SQ_DCSH
                                : c == '_' ? SQ_APC
                                           : SQ_NONE;
            if (kind == SQ_NONE) {
                *pat = at;
                return seq_handback(e, VTP_STOP_ESC, pat);
            }
            if (seq_append(e, q, &c, 1) < 0) {
                *pat = at;
                return seq_handback(e, VTP_STOP_CONTROL, pat);
            }
            at++;
            q->kind = kind;
            q->head = q->len;
            continue;
        }
        case SQ_U8: {
            /* The rest of a scalar that began in an earlier read. */
            for (;;) {
                if (at >= n) {
                    *pat = at;
                    return RUN_MORE;
                }
                if (seq_append(e, q, p + at, 1) < 0) {
                    *pat = at;
                    return seq_handback(e, VTP_STOP_CONTROL, pat);
                }
                uint32_t cp = 0;
                const int len = utf8_scan(q->buf, q->len, &cp);
                if (len < 0) {
                    *pat = at;
                    return seq_handback(e, VTP_STOP_HIGH, pat);
                }
                at++;
                if (len == 0)
                    continue;
                const int placed = scalar_dispatch(e, cp);
                if (placed == PUT_BLOCKED) {
                    *pat = at;
                    return seq_handback(e, VTP_STOP_UNICODE, pat);
                }
                if (placed < 0) {
                    *pat = at;
                    return seq_handback(e, VTP_STOP_CONTROL, pat);
                }
                seq_clear(q);
                *pat = at;
                return RUN_DONE;
            }
        }
        case SQ_CSI: {
            while (at < n) {
                const uint8_t c = p[at];
                if ((c >= '0' && c <= '9') || c == ';' || c == ':' || c == '"' || (c == '?' && q->len == 2)) {
                    if (q->len - 2 >= CSI_MAX) {
                        *pat = at;
                        return seq_handback(e, VTP_STOP_CSI_LONG, pat);
                    }
                    if (seq_append(e, q, &c, 1) < 0) {
                        *pat = at;
                        return seq_handback(e, VTP_STOP_CONTROL, pat);
                    }
                    at++;
                    continue;
                }
                if (c >= 0x40 && c <= 0x7e) {
                    at++;
                    const uint32_t reason = csi_dispatch(e, q->buf + 2, q->len - 2, c);
                    if (reason == VTP_STOP_TOKEN) {
                        *pat = at;
                        seq_clear(q);
                        BUMP(e, tokens, 1);
                        return RUN_TOKEN;
                    }
                    if (reason != 0) {
                        if (reason == VTP_STOP_CSI_FINAL)
                            BUMP_AT(e, csi_finals, c & 127, 1);
                        *pat = at - 1;
                        return seq_handback(e, reason, pat);
                    }
                    *pat = at;
                    seq_clear(q);
                    return RUN_DONE;
                }
                *pat = at;
                return seq_handback(e, VTP_STOP_CSI_SHAPE, pat);
            }
            *pat = at;
            return RUN_MORE;
        }
        case SQ_DCSH:
            *pat = at;
            return run_dcs_header(e, p, n, pat);
        case SQ_OSC:
        case SQ_DCS:
        case SQ_APC:
            *pat = at;
            return run_string(e, p, n, pat);
        default:
            *pat = at;
            return RUN_DONE;
        }
    }
}

/* ---- apply ---------------------------------------------------------------------------- */

static size_t apply(vtp_engine *e, const uint8_t *p, size_t n) {
    size_t at = 0;
    struct vtp_seq *q = &e->seq;
    e->stop = VTP_DONE;
    if (q->kind == SQ_NONE && q->len != 0)
        q->len = 0; /* a delivered token's bytes are not needed any more */
    if (q->kind != SQ_NONE) {
        q->from_prev = 1;
        q->pre_len = q->len;
        BUMP(e, continuations, 1);
        for (;;) {
            const int r = seq_run(e, p, n, &at);
            if (r == RUN_MORE) {
                q->from_prev = 1;
                q->pre_len = q->len;
                return n;
            }
            if (r == RUN_HANDBACK)
                return at;
            if (r == RUN_TOKEN) {
                e->stop = VTP_STOP_TOKEN;
                return at;
            }
            break;
        }
    }
    while (at < n) {
        const uint8_t c = p[at];
        if (c >= 0x20 && c <= 0x7e && e->lead_len) {
            /* A held prepend meets this scalar first: Grid.put_ascii hands it to put. */
            const int placed = scalar_dispatch(e, c);
            if (placed == PUT_BLOCKED) {
                e->stop = VTP_STOP_UNICODE;
                return at;
            }
            if (placed < 0) {
                e->stop = VTP_STOP_CONTROL;
                return at;
            }
            at++;
            continue;
        }
        if (c >= 0x20 && c <= 0x7e) {
            const size_t run = printable_run(p + at, n - at);
            size_t done;
            const int placed = put_run(e, p + at, run, &done);
            if (placed == PUT_BLOCKED) {
                e->stop = VTP_STOP_UNICODE;
                return at + done;
            }
            if (placed < 0) {
                e->stop = VTP_STOP_CONTROL;
                return at;
            }
            at += run;
            continue;
        }
        if (c >= 0xc2 && c <= 0xf4 && uni_ready()) {
            uint32_t cp = 0;
            const int len = utf8_scan(p + at, n - at, &cp);
            if (len > 0) {
                const int placed = scalar_dispatch(e, cp);
                if (placed == PUT_BLOCKED) {
                    e->stop = VTP_STOP_UNICODE;
                    return at;
                }
                if (placed < 0) {
                    e->stop = VTP_STOP_CONTROL;
                    return at;
                }
                at += (size_t)len;
                continue;
            }
            if (len == 0) {
                /* A scalar cut by the end of the read: keep its bytes until the next one. */
                q->kind = SQ_U8;
                q->len = 0;
                q->cls = CLS_UNDECIDED;
                q->stored = 0;
                q->esc = 0;
                q->begin = at;
                q->saved_start = e->last_start;
                if (seq_append(e, q, p + at, n - at) < 0) {
                    seq_clear(q);
                    e->stop = VTP_STOP_CONTROL;
                    return at;
                }
                BUMP(e, utf8_pending, 1);
                q->from_prev = 1;
                q->pre_len = q->len;
                return n;
            }
            e->stop = VTP_STOP_HIGH;
            return at;
        }
        switch (c) {
        case 7: /* BEL: no effect on the picture */
            clear_last(e);
            break;
        case 8: { /* BS */
            const int reverse = reverse_wrap(e);
            uint32_t count = 1;
            if (e->pending && reverse)
                count--;
            if (count && reverse && e->x == 0 && e->y > e->top &&
                e->view[slot_of(e, e->y - 1)]->wrapped) {
                e->y--;
                e->x = e->cols - 1;
            } else {
                e->x = e->x > count ? e->x - count : 0;
            }
            e->pending = 0;
            e->anchor_row = e->rows;
            e->touched |= 1u, e->lead_len = 0;
            clear_last(e);
            break;
        }
        case 9: { /* HT */
            if (e->x + 1 < e->cols)
                e->x++;
            while (e->x + 1 < e->cols && !e->tabs[e->x])
                e->x++;
            e->anchor_row = e->rows;
            clear_last(e);
            break;
        }
        case 10:
        case 11:
        case 12: { /* LF VT FF */
            const int cr = (e->options & VTP_OPT_CR_ON_LF) != 0;
            const int keep = e->pending && (e->options & VTP_OPT_PHANTOM_COLUMN) && !cr;
            e->anchor_row = e->rows;
            e->touched |= 1u, e->lead_len = 0;
            const int fed = line_feed(e, 0);
            if (fed != 0) {
                e->stop = fed > 0 ? VTP_STOP_UNICODE : VTP_STOP_CONTROL;
                return at;
            }
            if (cr)
                e->x = 0;
            e->pending = keep;
            clear_last(e);
            break;
        }
        case 13: /* CR */
            e->x = 0;
            e->pending = 0;
            e->anchor_row = e->rows;
            e->touched |= 1u, e->lead_len = 0;
            clear_last(e);
            break;
        case 27: {
            q->kind = SQ_ESC;
            q->len = 0;
            q->cls = CLS_UNDECIDED;
            q->stored = 0;
            q->esc = 0;
            q->from_prev = 0;
            q->begin = at;
            q->saved_start = e->last_start;
            e->last_start = (int64_t)(e->stream_pos + at);
            seq_append(e, q, &c, 1);
            at++;
            const int r = seq_run(e, p, n, &at);
            if (r == RUN_DONE)
                continue;
            if (r == RUN_MORE) {
                q->from_prev = 1;
                q->pre_len = q->len;
                return n;
            }
            if (r == RUN_TOKEN) {
                e->stop = VTP_STOP_TOKEN;
                return at;
            }
            return at; /* a hand back: e->stop names it and at is where the host resumes */
        }
        case 127:
            e->stop = VTP_STOP_DEL;
            return at;
        default:
            e->stop = c >= 0x80 ? VTP_STOP_HIGH : VTP_STOP_CONTROL;
            return at;
        }
        at++;
    }
    e->stop = VTP_DONE;
    return at;
}

/* ---- publication ---------------------------------------------------------------------- */

static vtp_row *freeze(vtp_engine *e, const vtp_row *work) {
    vtp_row *copy = row_new(e, work->occ ? work->occ : 1);
    if (copy == NULL)
        return NULL;
    memcpy(copy->cells, work->cells, (size_t)work->occ * VTP_COLUMN);
    copy->occ = work->occ;
    copy->wrapped = work->wrapped;
    copy->identity = work->identity;
    copy->flags = work->flags;
    if (work->ext != NULL && (copy->ext = ext_clone(work->ext)) == NULL) {
        row_unref(copy);
        return NULL;
    }
    BUMP(e, rows_copied, 1);
    BUMP(e, bytes_copied, (uint64_t)work->occ * VTP_COLUMN);
    return copy;
}

static vtp_snap *make_snap(vtp_engine *e, int count) {
    vtp_snap *s = malloc(sizeof(vtp_snap) + sizeof(vtp_row *) * e->rows);
    if (s == NULL)
        return NULL;
    BUMP(e, allocations, 1);
    live_add(sizeof(vtp_snap) + sizeof(vtp_row *) * e->rows);
    s->refs = 1;
    s->nrows = e->rows;
    s->serial = e->serial;
    s->hv = hist_view_get(e);
    s->charge = 0;
    s->scrolled = e->scrolled;
    s->y = e->y;
    s->x = e->x;
    s->pending = e->pending;
    s->styles = e->styles;
    ATOMIC_ADD(&e->styles->refs, 1u);
    if (e->strategy == VTP_COPY) {
        for (uint32_t slot = 0; slot < e->rows; slot++) {
            if (e->dirty[slot] || e->sealed[slot] == NULL) {
                vtp_row *frozen = freeze(e, e->view[slot]);
                if (frozen == NULL) {
                    e->failed = 1;
                    s->nrows = 0;
                    snap_unref(s);
                    return NULL;
                }
                if (e->sealed[slot] != NULL)
                    row_unref(e->sealed[slot]);
                e->sealed[slot] = frozen;
                e->dirty[slot] = 0;
            }
        }
    }
    for (uint32_t y = 0; y < e->rows; y++) {
        const uint32_t slot = slot_of(e, y);
        vtp_row *r = e->strategy == VTP_COPY ? e->sealed[slot] : e->view[slot];
        row_ref(r);
        s->rows[y] = r;
    }
    s->charge = e->meta_charge + e->hbytes;
    if (e->uni_seen) {
        for (uint32_t y = 0; y < e->rows; y++)
            s->charge += row_cost(e, s->rows[y]);
    } else {
        s->charge += (uint64_t)e->rows * e->row_charge;
    }
    if (e->strategy == VTP_COW)
        e->epoch++;
    if (count) {
        BUMP(e, snapshots, 1);
        BUMP(e, rows_sealed, e->rows);
    }
    return s;
}

static inline uint64_t mix(uint64_t h, uint64_t v) {
    return (h ^ v) * 0x100000001b3ull;
}

/* The picture's content, trailing zero cells ignored so row capacity never shows. */
static uint64_t row_content_hash(const vtp_row *r) {
    uint32_t n = r->occ;
    uint8_t *tmp = NULL;
    const uint8_t *cells = r->cells;
    if (r->cap == 0 && n) {
        tmp = malloc((size_t)n * VTP_COLUMN);
        if (tmp == NULL)
            return 0;
        row_expand(r, tmp);
        cells = tmp;
    }
    while (n) {
        uint64_t a, b;
        memcpy(&a, cells + (size_t)(n - 1) * VTP_COLUMN, 8);
        memcpy(&b, cells + (size_t)(n - 1) * VTP_COLUMN + 8, 8);
        if (a || b)
            break;
        n--;
    }
    uint64_t h = mix(mix(0xcbf29ce484222325ull, r->wrapped), r->identity);
    for (uint32_t i = 0; i < n; i++) {
        uint64_t a, b;
        memcpy(&a, cells + (size_t)i * VTP_COLUMN, 8);
        memcpy(&b, cells + (size_t)i * VTP_COLUMN + 8, 8);
        h = mix(mix(h, a), b);
        if ((a & EXTRA) != 0) {
            const struct vtp_extent *x = ext_find(r, i);
            for (uint32_t k = 0; x != NULL && k < x->len; k++)
                h = mix(h, x->text[k]);
            if (x != NULL && x->link != NULL) {
                /* The link by value, as pictures compare it. */
                h = mix(h, ((uint64_t)x->link->uri_len << 32) | x->link->id_len | ((uint64_t)x->link->has_id << 31));
                for (uint32_t k = 0; k < x->link->uri_len + x->link->id_len; k++)
                    h = mix(h, x->link->bytes[k]);
            }
        }
    }
    free(tmp);
    return mix(h, n);
}

static int publish(vtp_engine *e) {
    vtp_snap *s = make_snap(e, 1);
    if (s == NULL)
        return -1;
    e->serial++;
    s->serial = e->serial;
    s->scrolled = e->scrolled;
    s->y = e->y;
    s->x = e->x;
    s->pending = e->pending;
    e->ledger[(e->serial - 1) % VTP_LEDGER] = s->charge;
    e->digest = mix(mix(mix(mix(mix(e->digest, s->serial), s->charge),
                            ((uint64_t)e->y << 32) | e->x),
                        e->pending),
                    s->scrolled);
    if (s->hv != NULL)
        e->digest = mix(mix(e->digest, s->hv->count), s->hv->bytes);
    if (e->options & VTP_OPT_AUDIT) {
        for (uint32_t y = 0; y < s->nrows; y++)
            e->digest = mix(e->digest, row_content_hash(s->rows[y]));
        if (s->hv != NULL)
            for (uint32_t k = 0; k < s->hv->nspans; k++)
                for (uint32_t i = s->hv->spans[k].start; i < s->hv->spans[k].stop; i++)
                    e->digest = mix(e->digest, row_content_hash(s->hv->spans[k].chunk->rows[i]));
    }
    e->retained = e->latest != NULL && ATOMIC_LOAD(&e->latest->refs) > 1;
    if (e->latest != NULL)
        snap_release(e, e->latest);
    e->latest = s;
    e->changed = 0;
    e->meta_dirty = 0;
    e->py = e->y;
    e->px = e->x;
    e->ppending = e->pending;
    e->pscrolled = e->scrolled;
    e->phgen = e->hgen;
    BUMP(e, publications, 1);
    return 0;
}

/* Match Terminal._same_capture. A renderer follows row identities even when a replacement
 * looks the same. After a rollover, compare the styles named by the two tables of pen ids. */
static int rows_same(const vtp_row *a, const vtp_styles *ta, const vtp_row *b, const vtp_styles *tb) {
    if (a == b)
        return 1;
    if (a->identity != b->identity || a->wrapped != b->wrapped)
        return 0;
    const vtp_row *lo = a->occ <= b->occ ? a : b;
    const vtp_row *hi = lo == a ? b : a;
    if (ta != tb) {
        for (uint32_t i = 0; i < hi->occ; i++) {
            uint8_t ca[VTP_COLUMN] = {0}, cb[VTP_COLUMN] = {0};
            if (i < a->occ)
                memcpy(ca, a->cells + (size_t)i * VTP_COLUMN, VTP_COLUMN);
            if (i < b->occ)
                memcpy(cb, b->cells + (size_t)i * VTP_COLUMN, VTP_COLUMN);
            uint32_t pa, pb;
            memcpy(&pa, ca + 4, 4);
            memcpy(&pb, cb + 4, 4);
            if (memcmp(ca, cb, 4) != 0 || memcmp(ca + 8, cb + 8, 8) != 0 ||
                !style_eq(style_slot(ta, pa), style_slot(tb, pb)))
                return 0;
        }
    } else {
        if (memcmp(a->cells, b->cells, (size_t)lo->occ * VTP_COLUMN) != 0)
            return 0;
        const uint8_t *tail = hi->cells + (size_t)lo->occ * VTP_COLUMN;
        const size_t extra = (size_t)(hi->occ - lo->occ) * VTP_COLUMN;
        for (size_t i = 0; i < extra; i++)
            if (tail[i])
                return 0;
    }
    if (a->ext != NULL || b->ext != NULL) {
        const uint32_t na = a->ext != NULL ? a->ext->n : 0, nb = b->ext != NULL ? b->ext->n : 0;
        if (na != nb)
            return 0;
        for (uint32_t i = 0; i < na; i++) {
            const struct vtp_extent *x = &a->ext->ents[i];
            const struct vtp_extent *y = ext_find(b, x->col);
            if (y == NULL || y->len != x->len || memcmp(x->text, y->text, x->len) != 0 ||
                !link_equal(x->link, y->link))
                return 0;
        }
    }
    return 1;
}

/* Seal a new frame when its cursor, history, metadata or rows change. */
static int differs_from_published(vtp_engine *e) {
    if (e->meta_dirty || e->y != e->py || e->x != e->px || e->pending != e->ppending ||
        e->scrolled != e->pscrolled || e->hgen != e->phgen)
        return 1;
    if (!e->changed)
        return 0;
    const vtp_snap *last = e->latest;
    if (last == NULL)
        return 1;
    for (uint32_t y = 0; y < e->rows; y++) {
        const uint32_t slot = slot_of(e, y);
        const vtp_row *now = e->strategy == VTP_COPY && !e->dirty[slot] && e->sealed[slot] != NULL
                                 ? e->sealed[slot]
                                 : e->view[slot];
        if (!rows_same(now, e->styles, last->rows[y], last->styles))
            return 1;
    }
    return 0;
}

int vtp_seal_force(vtp_engine *e) {
    if (!e->loaded)
        return 0;
    return publish(e) == 0;
}

void vtp_hold_set(vtp_engine *e, int hold) { e->hold = hold != 0; }

void vtp_modes_set(vtp_engine *e, const uint8_t *own, size_t length, int own_sync) {
    memset(e->own, 0, sizeof e->own);
    memcpy(e->own, own, length < sizeof e->own ? length : sizeof e->own);
    e->own_sync = own_sync != 0;
}

int vtp_seal(vtp_engine *e) {
    if (!e->loaded || e->hold)
        return 0;
    if (!differs_from_published(e)) {
        e->changed = 0;
        return 0;
    }
    return publish(e) == 0;
}

size_t vtp_feed(vtp_engine *e, const uint8_t *data, size_t length, int seal) {
    BUMP(e, native_calls, 1);
    if (!e->loaded || e->failed) {
        e->stop = VTP_STOP_CONTROL;
        BUMP(e, bytes_handed_back, length);
        return 0;
    }
    const size_t used = apply(e, data, length);
    e->stream_pos += used;
    BUMP(e, bytes_applied, used);
    if (e->stop != VTP_STOP_TOKEN)
        BUMP(e, bytes_handed_back, length - used);
    if (used == length && e->stop != VTP_STOP_TOKEN) {
        if (seal)
            vtp_seal(e);
    } else if (e->stop != VTP_STOP_TOKEN && e->stop != VTP_DONE) {
        BUMP_AT(e, stops, e->stop < VTP_STOP_COUNT ? e->stop : VTP_STOP_CONTROL, 1);
    }
    return used;
}

uint32_t vtp_last_stop(const vtp_engine *e) { return e->stop; }
int vtp_failed(const vtp_engine *e) { return (int)e->failed; }

int vtp_token(const vtp_engine *e, uint32_t *code, const uint8_t **data, size_t *length,
              uint32_t *terminator) {
    if (e->stop != VTP_STOP_TOKEN)
        return 0;
    *code = e->tok_code;
    *data = e->seq.buf + e->tok_at;
    *length = e->tok_len;
    *terminator = e->tok_term;
    return 1;
}

void vtp_set_meta(vtp_engine *e, uint64_t meta_charge) {
    e->meta_charge = meta_charge;
    e->meta_dirty = 1;
}

void vtp_meta_clean(vtp_engine *e) { e->meta_dirty = 0; }

/* Take over the leading bytes of a scalar the host's decoder holds: the read that follows
 * completes it. Returns 0, or -1 when the bytes are not a valid unfinished prefix. */
int vtp_pending_set(vtp_engine *e, const uint8_t *bytes, size_t n) {
    uint32_t cp;
    if (!e->loaded || e->seq.kind != SQ_NONE || n == 0 || n > 3 || !uni_ready() ||
        utf8_scan(bytes, n, &cp) != 0)
        return -1;
    struct vtp_seq *q = &e->seq;
    q->kind = SQ_U8;
    q->len = 0;
    q->cls = CLS_UNDECIDED;
    q->stored = 0;
    q->esc = 0;
    q->begin = 0;
    q->saved_start = e->last_start;
    if (seq_append(e, q, bytes, n) < 0) {
        seq_clear(q);
        return -1;
    }
    q->from_prev = 1;
    q->pre_len = q->len;
    return 0;
}

size_t vtp_pending_length(const vtp_engine *e) {
    return e->seq.kind != SQ_NONE ? e->seq.len : 0;
}

size_t vtp_pending_take(vtp_engine *e, uint8_t *out, size_t capacity) {
    struct vtp_seq *q = &e->seq;
    if (q->kind == SQ_NONE)
        return 0;
    const size_t len = q->len;
    if (out == NULL || capacity < len)
        return len;
    memcpy(out, q->buf, len);
    e->c.bytes_applied -= len;
    (void)FAS(&g_counters.bytes_applied, (uint64_t)len);
    BUMP(e, bytes_handed_back, len);
    BUMP(e, pending_reclaimed, len);
    seq_clear(q);
    return len;
}

/* ---- lifecycle ------------------------------------------------------------------------ */

vtp_engine *vtp_new(const vtp_config *cfg) {
#ifdef VTP_BIG_ENDIAN
    (void)cfg;
    return NULL;
#else
    if (cfg == NULL || cfg->rows == 0 || cfg->cols == 0 || cfg->rows > 4096 || cfg->cols > 4096 ||
        cfg->strategy > VTP_COPY)
        return NULL;
    vtp_engine *e = calloc(1, sizeof *e);
    if (e == NULL)
        return NULL;
    e->rows = cfg->rows;
    e->cols = cfg->cols;
    e->options = cfg->options;
    e->strategy = cfg->strategy;
    e->meta_charge = cfg->meta_charge;
    e->row_charge = 16u + (VTP_COLUMN + 1u) * (uint64_t)cfg->cols;
    e->view = calloc(cfg->rows, sizeof(vtp_row *));
    e->sealed = calloc(cfg->rows, sizeof(vtp_row *));
    e->dirty = calloc(cfg->rows, 1);
    e->tabs = calloc(cfg->cols, 1);
    e->styles = styles_new();
    e->epoch = 1;
    e->digest = 0xcbf29ce484222325ull;
    e->anchor_row = cfg->rows;
    e->limits.max_osc = 131072;
    e->limits.max_dcs = 8388608;
    e->limits.max_apc = 4194304;
    e->limits.max_repeat = 4096;
    e->limits.hist_rows = 0;
    e->limits.hist_bytes = UINT64_MAX;
    if (!e->view || !e->sealed || !e->dirty || !e->tabs || !e->styles) {
        vtp_free(e);
        return NULL;
    }
    return e;
#endif
}

static void clear_view(vtp_engine *e) {
    for (uint32_t i = 0; i < e->rows; i++) {
        if (e->view[i] != NULL)
            row_unref(e->view[i]);
        if (e->sealed[i] != NULL)
            row_unref(e->sealed[i]);
        e->view[i] = e->sealed[i] = NULL;
        e->dirty[i] = 0;
    }
    if (e->latest != NULL) {
        snap_unref(e->latest);
        e->latest = NULL;
    }
}

void vtp_free(vtp_engine *e) {
    if (e == NULL)
        return;
    if (e->view != NULL && e->sealed != NULL && e->dirty != NULL)
        clear_view(e);
    hist_release_all(e);
    free(e->hc);
    for (uint32_t i = 0; i < e->nspare; i++)
        row_unref(e->spare[i]);
    link_unref(e->link);
    link_unref(e->sv_link);
    styles_unref(e->styles);
    free(e->seq.buf);
    free(e->view);
    free(e->sealed);
    free(e->dirty);
    free(e->tabs);
    free(e);
}

/* A failed load already owns the aux of the rows it built; release the rest. */
static void release_aux_from(void *const *aux, uint32_t from, uint32_t rows) {
    if (aux == NULL || aux_release == NULL)
        return;
    for (uint32_t k = from; k < rows; k++)
        if (aux[k] != NULL)
            aux_release(aux[k]);
}

/* Check one row the host hands over before any state changes: every cell is a legal packed
 * column of this layout, every multi-scalar cell has its entry, and the bytes the host charges
 * for the row are the bytes the engine would charge. */
static int row_validate(const vtp_engine *e, const uint8_t *row, const uint32_t *remap,
                        uint32_t remap_len, const vtp_ext_cell *ext, uint32_t ext_count,
                        uint32_t charge, int check_charge) {
    const uint32_t cols = e->cols;
    uint64_t total = 16u + 16ull * cols;
    uint32_t placeholders = 0;
    for (uint32_t c = 0; c < cols; c++) {
        const uint8_t *cell = row + (size_t)c * VTP_COLUMN;
        uint32_t word, pen;
        memcpy(&word, cell, 4);
        memcpy(&pen, cell + 4, 4);
        if (word & EXTRA) {
            uint64_t origin;
            memcpy(&origin, cell + 8, 8);
            if (word != EXTRA || pen != 0 || origin != 0)
                return VTP_ERR_ROW;
            placeholders++;
            continue;
        }
        if ((word & ~(WRITTEN | PROTECTED | CODE21 | (3u << ROLE_SHIFT))) != 0)
            return VTP_ERR_ROW;
        if (remap != NULL ? pen >= remap_len : pen != 0)
            return VTP_ERR_ROW;
        const uint32_t code = word & CODE21;
        if (code == EMPTY_CODE) {
            continue;
        }
        const uint32_t cp = code ^ 32u;
        if (cp > 0x10ffffu || (cp >= 0xd800u && cp <= 0xdfffu))
            return VTP_ERR_ROW;
        total += utf8_len(cp);
    }
    if (placeholders != ext_count)
        return VTP_ERR_ROW;
    for (uint32_t i = 0; i < ext_count; i++) {
        const vtp_ext_cell *x = &ext[i];
        uint32_t word;
        /* A linked wide glyph's continuation has a link and no text; no other entry is empty. */
        const int bare = x->link != NULL && x->role == VTP_ROLE_CONTINUATION && x->len == 0;
        if (x->col >= cols || (x->len == 0 && !bare) || x->len > VTP_EXT_TEXT ||
            (x->role > VTP_ROLE_WIDE && !bare) || x->pen >= e->styles->count ||
            (x->link != NULL && (x->link->object == NULL || x->link->uri == NULL)))
            return VTP_ERR_ROW;
        memcpy(&word, row + (size_t)x->col * VTP_COLUMN, 4);
        if (!(word & EXTRA))
            return VTP_ERR_ROW;
        uint32_t at = 0;
        while (at < x->len) {
            uint32_t cp;
            const int len = x->text[at] < 0x80 ? (cp = x->text[at], 1) : utf8_scan(x->text + at, x->len - at, &cp);
            if (len <= 0 || (cp >= 0xd800u && cp <= 0xdfffu))
                return VTP_ERR_ROW;
            at += (uint32_t)len;
        }
        total += x->len;
        for (uint32_t k = 0; k < i; k++)
            if (ext[k].col == x->col)
                return VTP_ERR_ROW;
        if (x->link != NULL) {
            /* The link's bytes count where a run of cells holding one object begins. */
            int run = 0;
            for (uint32_t k = 0; k < ext_count && !run; k++)
                run = x->col > 0 && ext[k].col == x->col - 1 && ext[k].link != NULL &&
                      ext[k].link->object == x->link->object;
            if (!run)
                total += (uint64_t)x->link->uri_len + x->link->id_len;
        }
    }
    if (remap != NULL)
        for (uint32_t k = 0; k < remap_len; k++)
            if (remap[k] >= e->styles->count)
                return VTP_ERR_STYLE;
    if (check_charge && total != charge)
        return VTP_ERR_ROW;
    return VTP_OK;
}

/* Copy a validated row into a block and rebuild its multi-scalar table and flags. */
static int row_install(vtp_engine *e, vtp_row *r, const uint8_t *row, const uint32_t *remap,
                       const vtp_ext_cell *ext, uint32_t ext_count) {
    uint32_t occ = e->cols;
    static const uint8_t zero[VTP_COLUMN];
    while (occ && memcmp(row + (size_t)(occ - 1) * VTP_COLUMN, zero, VTP_COLUMN) == 0)
        occ--;
    memcpy(r->cells, row, (size_t)occ * VTP_COLUMN);
    if (remap != NULL)
        for (uint32_t c = 0; c < occ; c++) {
            uint32_t word, pen;
            memcpy(&word, r->cells + (size_t)c * VTP_COLUMN, 4);
            if (word & EXTRA)
                continue;
            memcpy(&pen, r->cells + (size_t)c * VTP_COLUMN + 4, 4);
            pen = remap[pen];
            memcpy(r->cells + (size_t)c * VTP_COLUMN + 4, &pen, 4);
        }
    r->occ = occ;
    uint32_t flags = 0;
    struct vtp_link *shared = NULL; /* one record for a run of entries that name one object */
    for (uint32_t i = 0; i < ext_count; i++) {
        const vtp_ext_cell *x = &ext[i];
        uint8_t *cell = r->cells + (size_t)x->col * VTP_COLUMN;
        uint32_t first = x->len != 0 ? x->text[0] : 0;
        uint32_t first_len = 1;
        if (first >= 0x80) {
            uint32_t cp;
            first_len = (uint32_t)utf8_scan(x->text, x->len, &cp);
            first = cp;
        }
        const uint32_t code = x->len != 0 ? (first ^ 32u) & CODE21 : EMPTY_CODE;
        const uint32_t word = code | (x->role << ROLE_SHIFT) | ((x->flags & 1u) ? WRITTEN : 0) |
                              ((x->flags & 2u) ? PROTECTED : 0) | EXTRA;
        put_u32(cell, word);
        put_u32(cell + 4, x->pen);
        put_i64(cell + 8, x->origin);
        if (ext_set(r, x->col, x->text, x->len) < 0) {
            link_unref(shared);
            return VTP_ERR_MEMORY;
        }
        struct vtp_extent *entry = (struct vtp_extent *)ext_find(r, x->col);
        if (x->cell != NULL && aux_retain != NULL) {
            aux_retain(x->cell);
            entry->box->obj = x->cell;
        }
        if (x->link != NULL) {
            if (shared == NULL || shared->obj != x->link->object) {
                link_unref(shared);
                shared = link_new(e, x->link);
                if (shared == NULL)
                    return VTP_ERR_MEMORY;
            }
            entry->link = link_ref(shared);
        }
        /* A cluster, a wide glyph or its continuation can cut a wide cell; a linked scalar
         * is only text with a charge of its own. */
        const int plain = x->link != NULL && x->role == VTP_ROLE_NORMAL && x->len == first_len;
        flags |= plain ? VTP_ROW_UNI : (VTP_ROW_UNI | VTP_ROW_WIDE);
    }
    link_unref(shared);
    for (uint32_t c = 0; c < occ; c++) {
        uint32_t word;
        memcpy(&word, r->cells + (size_t)c * VTP_COLUMN, 4);
        if (word & EXTRA)
            continue;
        const uint32_t code = word & CODE21;
        if (code == EMPTY_CODE || (code ^ 32u) >= 0x80u)
            flags |= VTP_ROW_UNI;
        if ((word >> ROLE_SHIFT) & 3u)
            flags |= VTP_ROW_WIDE;
    }
    r->flags = flags;
    if (flags & VTP_ROW_UNI)
        e->uni_seen = 1;
    if (flags & VTP_ROW_WIDE)
        e->wide_seen = 1;
    return VTP_OK;
}

int vtp_load(vtp_engine *e, const vtp_state *st, const uint8_t *const *rows, const uint8_t *wrapped,
             const uint64_t *identity, void *const *aux, const uint32_t *const *remap,
             const uint32_t *remap_len, const vtp_ext_cell *const *ext, const uint32_t *ext_count,
             const uint32_t *charge, const uint8_t *tabs, uint32_t options, uint64_t meta_charge,
             const vtp_limits *limits) {
    if (e == NULL || st == NULL || rows == NULL || limits == NULL || st->y >= e->rows ||
        st->x >= e->cols || st->bottom >= e->rows || st->top > st->bottom)
        return VTP_ERR_ARGUMENT;
    for (uint32_t y = 0; y < e->rows; y++) {
        const uint32_t *map = remap != NULL ? remap[y] : NULL;
        const uint32_t map_len = map != NULL ? remap_len[y] : 0;
        const int status = row_validate(e, rows[y], map, map_len, ext != NULL ? ext[y] : NULL,
                                        ext_count != NULL ? ext_count[y] : 0,
                                        charge != NULL ? charge[y] : 0, charge != NULL);
        if (status != VTP_OK)
            return status;
    }
    if (st->pen >= e->styles->count)
        return VTP_ERR_STYLE;
    {
        const uint32_t full = VTP_STYLE_CHUNK * VTP_STYLE_CHUNKS;
        const uint32_t cap =
            limits->style_cap && limits->style_cap < full ? limits->style_cap : full;
        e->styles->cap = cap > e->styles->count ? cap : e->styles->count;
    }
    vtp_style pen;
    vtp_style_get(e->styles, st->pen, &pen);
    if (pen_set(e, &pen) < 0)
        return VTP_ERR_STYLE;
    e->loaded = 0;
    e->uni_seen = 0;
    e->lead_len = 0;
    e->wide_seen = e->hist_wide;
    clear_view(e);
    for (uint32_t y = 0; y < e->rows; y++) {
        vtp_row *r = row_new(e, e->cols);
        if (r == NULL) {
            release_aux_from(aux, y, e->rows);
            return VTP_ERR_MEMORY;
        }
        if (row_install(e, r, rows[y], remap != NULL ? remap[y] : NULL,
                        ext != NULL ? ext[y] : NULL, ext_count != NULL ? ext_count[y] : 0) != VTP_OK) {
            row_unref(r);
            release_aux_from(aux, y, e->rows);
            e->failed = 1;
            return VTP_ERR_MEMORY;
        }
        const uint32_t occ = r->occ;
        r->wrapped = wrapped[y] != 0;
        r->identity = identity[y];
        r->epoch = 0;
        r->aux = aux != NULL ? aux[y] : NULL;
        e->view[y] = r;
        if (e->strategy == VTP_COPY) {
            vtp_row *frozen = row_new(e, occ ? occ : 1);
            if (frozen == NULL) {
                release_aux_from(aux, y + 1, e->rows);
                return VTP_ERR_MEMORY;
            }
            memcpy(frozen->cells, r->cells, (size_t)occ * VTP_COLUMN);
            frozen->occ = occ;
            frozen->wrapped = r->wrapped;
            frozen->identity = r->identity;
            frozen->flags = r->flags;
            frozen->ext = ext_clone(r->ext);
            if (r->ext != NULL && frozen->ext == NULL) {
                row_unref(frozen);
                release_aux_from(aux, y + 1, e->rows);
                return VTP_ERR_MEMORY;
            }
            frozen->aux = r->aux;
            r->aux = NULL;
            e->sealed[y] = frozen;
        }
    }
    e->options = options;
    e->top = st->top;
    e->bottom = st->bottom;
    e->meta_charge = meta_charge;
    e->limits = *limits;
    e->base = 0;
    e->y = st->y;
    e->x = st->x;
    e->pending = st->pending != 0;
    e->anchor_row = st->anchor_row;
    e->anchor_col = st->anchor_col;
    e->last = st->last;
    e->glyph = st->glyph;
    e->sequence = st->sequence;
    e->scrolled = st->scrolled;
    if (tabs != NULL)
        memcpy(e->tabs, tabs, e->cols);
    seq_clear(&e->seq);
    e->stream_pos = 0;
    e->last_start = -1;
    e->touched = 0;
    e->scr_seen = e->scr_touched = e->sv_scrolled = 0;
    e->sv_valid = e->sv_native = 0;
    link_unref(e->link);
    link_unref(e->sv_link);
    e->link = e->sv_link = NULL;
    e->epoch++;
    e->changed = 0;
    e->meta_dirty = 0;
    e->py = e->y;
    e->px = e->x;
    e->ppending = e->pending;
    e->pscrolled = e->scrolled;
    e->phgen = e->hgen;
    e->stop = VTP_DONE;
    /* The loaded picture is the last one published: later seals compare against it. */
    e->retained = 0;
    e->latest = make_snap(e, 0);
    if (e->latest == NULL)
        return VTP_ERR_MEMORY;
    e->loaded = 1;
    return VTP_OK;
}

/* ---- accessors ------------------------------------------------------------------------ */

uint64_t vtp_serial(const vtp_engine *e) { return e->serial; }
uint64_t vtp_digest(const vtp_engine *e) { return e->digest; }

size_t vtp_ledger(const vtp_engine *e, uint64_t *out, size_t capacity) {
    size_t count = e->serial < VTP_LEDGER ? (size_t)e->serial : VTP_LEDGER;
    if (count > capacity)
        count = capacity;
    for (size_t i = 0; i < count; i++)
        out[i] = e->ledger[(e->serial - count + i) % VTP_LEDGER];
    return count;
}

vtp_snap *vtp_latest(vtp_engine *e) {
    if (e->latest != NULL) {
        ATOMIC_ADD(&e->latest->refs, 1u);
        e->retained = 1; /* the host holds a publication from here on */
    }
    return e->latest;
}

void vtp_state_get(const vtp_engine *e, vtp_state *st) {
    st->y = e->y;
    st->x = e->x;
    st->pending = e->pending;
    st->anchor_row = e->anchor_row;
    st->anchor_col = e->anchor_col;
    st->last = e->last;
    st->glyph = e->glyph;
    st->sequence = e->sequence;
    st->scrolled = e->scrolled;
    st->pen = e->pen;
    st->last_start = e->last_start;
    st->touched = e->touched | (e->scr_seen ? 2u : 0u) | (e->scr_touched ? 4u : 0u);
    st->top = e->top;
    st->bottom = e->bottom;
    st->options = e->options;
}

void vtp_counters_global(vtp_counters *c, int reset) {
    const uint64_t *src = (const uint64_t *)&g_counters;
    uint64_t *dst = (uint64_t *)c;
    for (size_t i = 0; i < sizeof *c / sizeof(uint64_t); i++)
        dst[i] = __atomic_load_n(&src[i], __ATOMIC_RELAXED);
    c->live_bytes = __atomic_load_n(&g_live_bytes, __ATOMIC_ACQUIRE);
    c->peak_live_bytes = __atomic_load_n(&g_peak_live_bytes, __ATOMIC_ACQUIRE);
    c->links_live = __atomic_load_n(&g_links_live, __ATOMIC_ACQUIRE);
    if (reset) {
        uint64_t *g = (uint64_t *)&g_counters;
        for (size_t i = 0; i < sizeof g_counters / sizeof(uint64_t); i++)
            __atomic_store_n(&g[i], 0, __ATOMIC_RELAXED);
        /* a new measurement window starts here */
        __atomic_store_n(&g_peak_live_bytes, __atomic_load_n(&g_live_bytes, __ATOMIC_ACQUIRE),
                         __ATOMIC_RELAXED);
    }
}

void vtp_counters_get(const vtp_engine *e, vtp_counters *c) {
    *c = e->c;
    c->live_bytes = __atomic_load_n(&g_live_bytes, __ATOMIC_ACQUIRE);
    c->peak_live_bytes = __atomic_load_n(&g_peak_live_bytes, __ATOMIC_ACQUIRE);
    c->links_live = __atomic_load_n(&g_links_live, __ATOMIC_ACQUIRE);
}

/* Install the host's archive in place of the ring (a fresh load, a restored checkpoint, or Python
 * changes the engine did not see). Rows are validated first; nothing changes on an error. */
int vtp_hist_load(vtp_engine *e, uint32_t count, const uint8_t *const *rows, const uint8_t *wrapped,
                  const uint64_t *identity, void *const *aux, const uint32_t *const *remap,
                  const uint32_t *remap_len, const vtp_ext_cell *const *ext,
                  const uint32_t *ext_count, const uint32_t *charge) {
    if (e == NULL || !e->loaded)
        return VTP_ERR_ARGUMENT;
    for (uint32_t i = 0; i < count; i++) {
        const uint32_t *map = remap != NULL ? remap[i] : NULL;
        const uint32_t map_len = map != NULL ? remap_len[i] : 0;
        const int status = row_validate(e, rows[i], map, map_len, ext != NULL ? ext[i] : NULL,
                                        ext_count != NULL ? ext_count[i] : 0,
                                        charge != NULL ? charge[i] : 0, charge != NULL);
        if (status != VTP_OK)
            return status;
    }
    hist_release_all(e);
    for (uint32_t i = 0; i < count; i++) {
        uint32_t occ = e->cols;
        static const uint8_t zero[VTP_COLUMN];
        while (occ && memcmp(rows[i] + (size_t)(occ - 1) * VTP_COLUMN, zero, VTP_COLUMN) == 0)
            occ--;
        vtp_row *r = row_new(e, occ ? occ : 1);
        if (r == NULL || row_install(e, r, rows[i], remap != NULL ? remap[i] : NULL,
                                     ext != NULL ? ext[i] : NULL,
                                     ext_count != NULL ? ext_count[i] : 0) != VTP_OK) {
            if (r != NULL)
                row_unref(r);
            release_aux_from(aux, i, count);
            hist_release_all(e);
            e->failed = 1;
            return VTP_ERR_MEMORY;
        }
        r->wrapped = wrapped[i] != 0;
        r->identity = identity[i];
        r->aux2 = aux != NULL ? aux[i] : NULL; /* Python archived these rows itself */
        if (hist_append(e, r, row_cost(e, r)) < 0) {
            row_unref(r);
            release_aux_from(aux, i + 1, count);
            hist_release_all(e);
            e->failed = 1;
            return VTP_ERR_MEMORY;
        }
    }
    BUMP(e, hist_loaded, count);
    if (e->latest != NULL) {
        snap_unref(e->latest);
        e->latest = make_snap(e, 0);
    }
    e->phgen = e->hgen;
    return VTP_OK;
}

/* After vtp_load and the archive load: the picture the host last published is the loaded one except
 * in the listed viewport rows, and it may differ in cursor, scrolled count, archive and metadata.
 * Install that publication as the baseline later seals compare against, so a terminal that
 * attaches in the middle of a read publishes exactly when Python would. The rows are copies; the
 * working viewport is untouched. Rows are validated first; nothing changes on an error. */
int vtp_baseline(vtp_engine *e, uint32_t count, const uint32_t *ys, const uint8_t *const *rows,
                 const uint8_t *wrapped, const uint64_t *identity,
                 const uint32_t *const *remap, const uint32_t *remap_len,
                 const vtp_ext_cell *const *ext, const uint32_t *ext_count, const uint32_t *charge,
                 const vtp_state *published, int hist_same, int meta_differs) {
    if (e == NULL || !e->loaded || e->latest == NULL || published == NULL ||
        (count && identity == NULL) ||
        published->y >= e->rows || published->x >= e->cols)
        return VTP_ERR_ARGUMENT;
    for (uint32_t i = 0; i < count; i++) {
        if (ys[i] >= e->rows)
            return VTP_ERR_ARGUMENT;
        const uint32_t *map = remap != NULL ? remap[i] : NULL;
        const uint32_t map_len = map != NULL ? remap_len[i] : 0;
        const int status = row_validate(e, rows[i], map, map_len, ext != NULL ? ext[i] : NULL,
                                        ext_count != NULL ? ext_count[i] : 0,
                                        charge != NULL ? charge[i] : 0, charge != NULL);
        if (status != VTP_OK)
            return status;
    }
    for (uint32_t i = 0; i < count; i++) {
        vtp_row *r = row_new(e, e->cols);
        if (r == NULL || row_install(e, r, rows[i], remap != NULL ? remap[i] : NULL,
                                     ext != NULL ? ext[i] : NULL,
                                     ext_count != NULL ? ext_count[i] : 0) != VTP_OK) {
            if (r != NULL)
                row_unref(r);
            e->failed = 1;
            return VTP_ERR_MEMORY;
        }
        r->wrapped = wrapped[i] != 0;
        r->identity = identity[i];
        row_unref(e->latest->rows[ys[i]]);
        e->latest->rows[ys[i]] = r;
    }
    e->py = published->y;
    e->px = published->x;
    e->ppending = published->pending != 0;
    e->pscrolled = published->scrolled;
    e->phgen = hist_same ? e->hgen : e->hgen - 1;
    e->changed = 1;
    e->meta_dirty = meta_differs != 0;
    return VTP_OK;
}

vtp_hview *vtp_hist_view(vtp_engine *e) { return hist_view_get(e); }
void vtp_hview_retain(vtp_hview *v) {
    if (v != NULL)
        ATOMIC_ADD(&v->refs, 1u);
}
void vtp_hview_release(vtp_hview *v) { hview_unref(v); }
void *vtp_hview_aux(const vtp_hview *v) {
    return v != NULL ? __atomic_load_n(&v->aux, __ATOMIC_ACQUIRE) : NULL;
}
void *vtp_hview_aux_install(vtp_hview *v, void *aux) {
    void *expected = NULL;
    if (__atomic_compare_exchange_n(&v->aux, &expected, aux, 0, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE))
        return aux;
    return expected;
}
uint64_t vtp_hview_count(const vtp_hview *v) { return v != NULL ? v->count : 0; }
uint64_t vtp_hview_bytes(const vtp_hview *v) { return v != NULL ? v->bytes : 0; }
uint64_t vtp_hview_shared_bytes(const vtp_hview *view, uint64_t added, uint32_t cols) {
    if (view == NULL || added >= view->count)
        return 0;
    uint64_t shared = view->bytes;
    for (uint32_t k = view->nspans; k && added; --k) {
        const struct vtp_hspan *span = &view->spans[k - 1];
        for (uint32_t i = span->stop; i > span->start && added; --i, --added) {
            const uint64_t cost = row_scan(span->chunk->rows[i - 1], cols);
            if (cost >= shared)
                return 0;
            shared -= cost;
        }
    }
    return shared;
}

uint32_t vtp_hview_chunks(const vtp_hview *v) { return v != NULL ? v->nspans : 0; }
vtp_row *const *vtp_hview_chunk(const vtp_hview *v, uint32_t k, uint32_t *start, uint32_t *stop,
                                vtp_styles **styles) {
    *start = v->spans[k].start;
    *stop = v->spans[k].stop;
    *styles = v->spans[k].chunk->styles;
    return v->spans[k].chunk->rows;
}
vtp_hview *vtp_snap_hist(const vtp_snap *s) { return s->hv; }

vtp_row *vtp_view_row(vtp_engine *e, uint32_t y) {
    const uint32_t slot = slot_of(e, y);
    if (e->strategy == VTP_COPY && !e->dirty[slot] && e->sealed[slot] != NULL)
        return e->sealed[slot];
    return e->view[slot];
}

void vtp_snap_retain(vtp_snap *s) { ATOMIC_ADD(&s->refs, 1u); }
void vtp_snap_release(vtp_snap *s) { snap_unref(s); }
uint32_t vtp_snap_rows(const vtp_snap *s) { return s->nrows; }
uint64_t vtp_snap_serial(const vtp_snap *s) { return s->serial; }
uint64_t vtp_snap_charge(const vtp_snap *s) { return s->charge; }
uint64_t vtp_snap_scrolled(const vtp_snap *s) { return s->scrolled; }
void vtp_snap_cursor(const vtp_snap *s, uint32_t *y, uint32_t *x, uint32_t *pending) {
    *y = s->y;
    *x = s->x;
    *pending = s->pending;
}
vtp_row *vtp_snap_row(const vtp_snap *s, uint32_t y) { return s->rows[y]; }
vtp_styles *vtp_snap_styles(const vtp_snap *s) { return s->styles; }
void vtp_styles_retain(vtp_styles *t) { ATOMIC_ADD(&t->refs, 1u); }
void vtp_styles_release(vtp_styles *t) { styles_unref(t); }

const uint8_t *vtp_row_data(const vtp_row *r, uint32_t *cells) {
    *cells = r->occ;
    return r->cap ? r->cells : NULL;
}
uint32_t vtp_row_cells(const vtp_row *r) { return r->occ; }
void vtp_row_copy(const vtp_row *r, uint8_t *out) { row_expand(r, out); }
const uint8_t *vtp_row_text(const vtp_row *r, uint32_t *length) {
    if (r->cap)
        return NULL;
    *length = r->occ;
    return r->cells + (size_t)r->nruns * sizeof(struct vtp_crun);
}
uint32_t vtp_row_wrapped(const vtp_row *r) { return r->wrapped; }
uint64_t vtp_row_identity(const vtp_row *r) { return r->identity; }
void *vtp_row_aux(const vtp_row *r) { return __atomic_load_n(&r->aux, __ATOMIC_ACQUIRE); }
uint32_t vtp_row_flags(const vtp_row *r) { return r->flags; }
void *vtp_row_ext_cell(const vtp_row *r, uint32_t i) {
    return __atomic_load_n(&r->ext->ents[i].box->obj, __ATOMIC_ACQUIRE);
}
void *vtp_row_ext_cell_install(vtp_row *r, uint32_t i, void *cell) {
    void *expected = NULL;
    if (__atomic_compare_exchange_n(&r->ext->ents[i].box->obj, &expected, cell, 0, __ATOMIC_ACQ_REL,
                                    __ATOMIC_ACQUIRE))
        return cell;
    return expected;
}
void *vtp_row_ext_link(const vtp_row *r, uint32_t i) {
    const struct vtp_link *l = r->ext->ents[i].link;
    return l != NULL ? l->obj : NULL;
}
uint64_t vtp_row_charge(const vtp_row *r, uint32_t cols) { return row_scan(r, cols); }
uint32_t vtp_row_ext_count(const vtp_row *r) { return r->ext != NULL ? r->ext->n : 0; }
void vtp_row_ext(const vtp_row *r, uint32_t i, uint32_t *col, const uint8_t **text, uint32_t *len) {
    *col = r->ext->ents[i].col;
    *text = r->ext->ents[i].text;
    *len = r->ext->ents[i].len;
}
/* Grid.leading: the prepend the host holds, handed over at attach and read back at adoption. */
int vtp_leading_set(vtp_engine *e, const uint8_t *bytes, size_t n) {
    if (!e->loaded || n > VTP_EXT_TEXT)
        return -1;
    memcpy(e->lead, bytes, n);
    e->lead_len = (uint32_t)n;
    return 0;
}
size_t vtp_leading_get(const vtp_engine *e, const uint8_t **text) {
    *text = e->lead;
    return e->lead_len;
}
size_t vtp_last_text(const vtp_engine *e, const uint8_t **text) {
    *text = e->last_u8;
    return e->last_len;
}

void *vtp_row_aux2(const vtp_row *r) { return __atomic_load_n(&r->aux2, __ATOMIC_ACQUIRE); }
void *vtp_row_aux2_install(vtp_row *r, void *aux) {
    void *expected = NULL;
    if (__atomic_compare_exchange_n(&r->aux2, &expected, aux, 0, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE))
        return aux;
    return expected;
}
void *vtp_row_aux_install(vtp_row *r, void *aux) {
    void *expected = NULL;
    if (__atomic_compare_exchange_n(&r->aux, &expected, aux, 0, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE))
        return aux;
    return expected;
}
void vtp_row_retain(vtp_row *r) { row_ref(r); }
void vtp_row_release(vtp_row *r) { row_unref(r); }

void vtp_row_metrics(const vtp_row *r, uint32_t *used, uint32_t *written) {
    uint32_t u = 0, w = 0;
    if (r->cap == 0) {
        const struct vtp_crun *runs = (const struct vtp_crun *)(const void *)r->cells;
        for (uint32_t k = 0; k < r->nruns; k++) {
            const uint32_t stop = k + 1 < r->nruns ? runs[k + 1].start : r->occ;
            if (!(runs[k].pen & CRUN_GAP))
                u = w = stop;
            else if (runs[k].pen & ~CRUN_GAP)
                u = stop;
        }
        *used = u;
        *written = w;
        return;
    }
    for (uint32_t i = 0; i < r->occ; i++) {
        uint32_t word, pen;
        memcpy(&word, r->cells + (size_t)i * VTP_COLUMN, 4);
        memcpy(&pen, r->cells + (size_t)i * VTP_COLUMN + 4, 4);
        if (word || pen)
            u = i + 1;
        if (word & WRITTEN)
            w = i + 1;
    }
    *used = u;
    *written = w;
}
