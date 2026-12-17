/* SPDX-License-Identifier: MIT
 *
 * The libvt C API for packed rows owned by the engine.
 *
 * Scope of this revision: printable ASCII, the line controls BEL BS HT LF VT FF CR, CSI sequences
 * without a private prefix or intermediates (SGR with colon forms, cursor movement, ED EL ECH,
 * REP), and opaque control strings (OSC DCS APC) that have no effect on the terminal. OSC 0, 1, 2
 * and 8 end in a token that the host applies; the engine writes the current hyperlink into every
 * cell it places. Any other byte or sequence stops the feed at its exact
 * offset; the caller (Python) adopts the engine state and parses from there. A sequence that
 * continues across feed calls stays inside the engine as pending bytes, and the host reads them back
 * when it adopts the state. The engine never calls back into the host and keeps no pointer into
 * caller memory.
 *
 * Column layout (little endian), identical to the Packed Cells row:
 *   u32 word   (ch ^ 32) | WRITTEN (1 << 23); zero is an unwritten default space
 *   u32 pen    index into the engine's style table; zero is the default style
 *   i64 origin glyph identity; negative in the alternate buffer
 *
 * Threading. One engine belongs to one caller at a time: the host serializes every call that takes
 * a vtp_engine. Snapshots, rows and style tables are immutable once published and carry atomic
 * reference counts, so any thread may read, retain and release them while the engine keeps
 * running. Process-wide counters are atomic.
 */
#ifndef VTENGINE_H
#define VTENGINE_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#ifndef VTP_ABI_VERSION
#define VTP_ABI_VERSION 7008u
#endif
#define VTP_COLUMN 16u
#define VTP_LEDGER 64u
#define VTP_STYLE_CHUNK 256u
#define VTP_STYLE_CHUNKS 512u /* 131072 styles per table */
#define VTP_HCHUNK 256u      /* history rows per shared chunk */
#define VTP_SPARE 512u       /* recycled row blocks kept per engine */
#define VTP_EXT_TEXT 64u     /* UTF-8 bytes of one multi-scalar cell the engine keeps */
#define VTP_ROW_UNI 1u       /* a cell whose charge is not one byte */
#define VTP_ROW_WIDE 2u      /* a wide, continuation, spacer or multi-scalar cell */
#define VTP_ROLE_NORMAL 0u
#define VTP_ROLE_WIDE 1u
#define VTP_ROLE_CONTINUATION 2u
#define VTP_ROLE_SPACER 3u
#define VTP_TOKEN_DSR_BASE 1000000u /* token code of CSI 5 n and CSI 6 n: base + parameter */
#define VTP_TOKEN_MODE_BASE 2000000u /* token code of CSI ? n h and l: base + 2 n + (1 for h) */
#define VTP_TOKEN_ANSI_BASE 3000000u /* token code of CSI n h and l for ANSI modes 4 and 20: base + 2 n + (1 for h) */
#define VTP_OWN_ANSI 2048u           /* bit index of ANSI mode n in the owned-mode bitmap: base + n */

enum vtp_option {
    VTP_OPT_CR_ON_LF = 1u << 0,       /* newline mode (private mode 10020) */
    VTP_OPT_PHANTOM_COLUMN = 1u << 1, /* pending wrap survives LF (profile flag) */
    VTP_OPT_KEEP_LAST = 1u << 2,      /* controls keep the last graphic (REP profile flag) */
    VTP_OPT_NEGATIVE = 1u << 3,       /* alternate buffer: negative origins, no scrolled_total */
    VTP_OPT_REVERSE_WRAP = 1u << 4,   /* BS may move to the end of a wrapped previous row */
    VTP_OPT_TRACK_GRAPHICS = 1u << 5, /* an APC that starts with G belongs to the host */
    VTP_OPT_AUDIT = 1u << 6,          /* fold every row's cells and identity into the digest */
    VTP_OPT_SEVER_HISTORY = 1u << 7,  /* ED, EL and EL at the top row unwrap the last history row */
    VTP_OPT_NOWRAP = 1u << 8,         /* autowrap off (private mode 7 reset): the engine toggles it itself */
    VTP_OPT_ORIGIN = 1u << 9,         /* origin mode (private mode 6): the engine toggles it itself */
    VTP_OPT_TOP_HISTORY = 1u << 10,   /* a region whose top margin is below the first row still archives (profile flag) */
    VTP_OPT_PROTECT = 1u << 11,       /* DECSCA: cells written are protected; the engine toggles it itself */
    VTP_OPT_ERASE_TO_HISTORY = 1u << 12, /* ED 2 / ED 0 from origin archives primary screen */
    VTP_OPT_NO_HPR_VPR = 1u << 13,       /* HPR (a) and VPR (e) hand back to host */
    VTP_OPT_REP_NO_WRAP = 1u << 14       /* REP (b) does not wrap; hand back to host */
};

enum vtp_strategy {
    VTP_COW = 0,  /* shared refcounted row handles, copied before the first write */
    VTP_COPY = 1  /* private working rows, dirty rows frozen into copies at each seal */
};

/* Why a feed call returned before the end of its input, or what it is waiting for. */
enum vtp_stop {
    VTP_DONE = 0,
    VTP_STOP_ESC = 1,         /* ESC followed by a byte the engine does not open a sequence for */
    VTP_STOP_CONTROL = 2,     /* a C0 control other than BEL BS HT LF VT FF CR, or allocation */
    VTP_STOP_HIGH = 3,        /* a byte >= 0x80: UTF-8 or C1 */
    VTP_STOP_DEL = 4,         /* 0x7f */
    VTP_STOP_CSI_FINAL = 5,   /* a complete CSI whose final byte the host owns */
    VTP_STOP_CSI_SHAPE = 6,   /* private prefix, intermediate, odd byte, too many parameters */
    VTP_STOP_CSI_LONG = 7,    /* more bytes than a native CSI holds, or a number over 9 digits */
    VTP_STOP_OSC_HOST = 8,    /* an OSC whose code has an effect the host owns */
    VTP_STOP_DCS_HOST = 9,    /* a DCS with a prefix, intermediate or final the host owns */
    VTP_STOP_APC_HOST = 10,   /* an APC for the graphics tracker */
    VTP_STOP_STRING_ESC = 11, /* ESC inside a string that does not end it */
    VTP_STOP_STRING_LIMIT = 12, /* a string payload that would pass its byte budget */
    VTP_STOP_LAST_OPAQUE = 13,  /* REP while the host holds a last graphic the engine cannot copy */
    VTP_STOP_STYLE_FULL = 14,   /* the style table is full */
    VTP_STOP_ERASE_MODE = 15,   /* ED 3 or ED 22 */
    VTP_STOP_TOKEN = 16,        /* not a hand back: a completed OSC 0, 1, 2 or 8 or DSR waits for the host */
    VTP_STOP_UNICODE = 17,      /* text the engine does not own: invalid UTF-8, C1, a join that changes
                                   width, a prepend, an overwrite of a wide glyph, a long cluster */
    VTP_STOP_COUNT = 18
};

enum vtp_error {
    VTP_OK = 0,
    VTP_ERR_ARGUMENT = -1,
    VTP_ERR_ROW = -2,    /* a loaded row holds a cell this revision cannot represent */
    VTP_ERR_MEMORY = -3,
    VTP_ERR_ENDIAN = -4,
    VTP_ERR_STYLE = -5   /* the style table cannot hold what was loaded */
};

typedef struct vtp_engine vtp_engine;
typedef struct vtp_snap vtp_snap;
typedef struct vtp_row vtp_row;
typedef struct vtp_styles vtp_styles;
typedef struct vtp_hview vtp_hview;

typedef struct {
    uint32_t rows, cols;
    uint32_t options;
    uint32_t strategy;
    uint64_t meta_charge; /* bytes charged to every publication besides its rows */
} vtp_config;

/* Byte budgets and the repeat cap the host's Limits set; the engine applies them exactly. */
typedef struct {
    uint64_t max_osc, max_dcs, max_apc;
    uint32_t max_repeat;
    uint64_t hist_rows;  /* Config.scrollback; zero keeps no history */
    uint64_t hist_bytes; /* Limits.max_scrollback_bytes */
    uint64_t max_grapheme; /* Limits.max_grapheme_codepoints */
    uint32_t uni;        /* VTP_UNI_* */
    uint32_t style_cap;  /* styles one table may hold, below the table's capacity; zero for no limit */
} vtp_limits;

enum vtp_uni {
    VTP_UNI_AMBIGUOUS_WIDE = 1u << 0, /* UnicodeBehavior.ambiguous_width == 2 */
    VTP_UNI_VS15_NARROWS = 1u << 1,
    VTP_UNI_VS16_WIDENS = 1u << 2,
    VTP_UNI_VS16_ALWAYS = 1u << 3,
    VTP_UNI_CLUSTERING = 1u << 4      /* private mode 2027 is set */
};

/* An OSC 8 hyperlink as the host holds it. The engine keeps its own reference to object, the
 * host's Hyperlink, and hands that same object back, so the identity of a link survives. uri and id
 * are the UTF-8 the host charges and compares; id is NULL for no identifier and a pointer to zero
 * bytes for an empty one. Two links are equal when uri and id are, and share a charge when they
 * are the same object. */
typedef struct {
    void *object;
    const uint8_t *uri, *id;
    uint32_t uri_len, id_len;
} vtp_link_desc;

/* A cell the Python layout keeps in its extras table: a cluster of more than one scalar, or a
 * cell that carries a hyperlink (then text is one scalar, or empty for a wide glyph's
 * continuation). Its place in the row and what the host rebuilds it from. flags: bit 0 written,
 * bit 1 protected. */
typedef struct {
    uint32_t col, role, flags, pen;
    int64_t origin;
    uint32_t len;
    const uint8_t *text; /* UTF-8, at most VTP_EXT_TEXT bytes */
    void *cell;          /* the host's Cell object for it, or NULL; the engine keeps its own reference */
    const vtp_link_desc *link; /* the cell's hyperlink, or NULL */
} vtp_ext_cell;

/* Install the width and grapheme property tables (libvt's own, a two-stage array of 16-bit words:
 * index[cp >> 8] selects a block of 256 words). Returns 0, or -1 when the tables are malformed or
 * differ from tables installed earlier. Until a table is installed, bytes >= 0x80 stop a feed. */
int vtp_unicode_set(const uint16_t *index, uint32_t index_count, const uint16_t *blocks,
                    uint32_t block_count);

/* A cell style: color = kind << 24 | value, kind 0 none, 1 ANSI 0-15, 2 indexed 0-255, 3 RGB. */
typedef struct {
    uint32_t fg, bg, underline_color;
    uint32_t attrs; /* bits 0-2 underline kind, then bold dim italic blink reverse conceal strike
                       overline from bit 8 */
} vtp_style;

/* Terminal state exchanged with the host at attach and adopt. */
typedef struct {
    uint32_t y, x;
    uint32_t pending;
    uint32_t anchor_row; /* equal to rows when no anchor */
    uint32_t anchor_col;
    int32_t last;        /* 0 cleared, > 0 the last graphic scalar, -2 a graphic only the host holds,
                            -3 a cluster longer than one scalar (vtp_last_text) */
    uint64_t glyph;      /* glyph_sequence */
    uint64_t sequence;   /* row identity sequence */
    uint64_t scrolled;   /* scrolled_total */
    uint32_t pen;        /* style id of the current rendition */
    int64_t last_start;  /* stream offset (since load) of the last ESC the engine consumed, or -1 */
    uint32_t touched;    /* bit 0: an operation that sets Grid.leading ran since load */
    uint32_t top, bottom; /* DECSTBM scroll region, inclusive rows (full height when 0 and rows - 1) */
    uint32_t options;    /* the engine's current options (read back: origin, protect, autowrap) */
} vtp_state;

typedef struct {
    uint64_t native_calls;
    uint64_t bytes_applied;
    uint64_t bytes_handed_back;
    uint64_t stops[VTP_STOP_COUNT];
    uint64_t publications;
    uint64_t snapshots;
    uint64_t rows_sealed;     /* row handles placed in snapshots */
    uint64_t rows_copied;     /* row blocks cloned (COW) or frozen (COPY) */
    uint64_t bytes_copied;
    uint64_t allocations;     /* malloc calls for rows and snapshots */
    uint64_t live_bytes;      /* bytes in live row blocks and snapshots */
    uint64_t peak_live_bytes;
    uint64_t scrolls;
    uint64_t csi_applied;     /* complete CSI sequences applied */
    uint64_t sgr_applied;
    uint64_t cursor_applied;
    uint64_t erase_applied;
    uint64_t rep_applied;
    uint64_t rep_cells;       /* cells written by REP */
    uint64_t strings_skipped; /* OSC, DCS and APC without an effect, skipped whole */
    uint64_t string_bytes;    /* payload bytes inside those strings */
    uint64_t tokens;          /* OSC 0, 1, 2 and 8 delivered to the host */
    uint64_t continuations;   /* calls that resumed a sequence begun in an earlier call */
    uint64_t pending_reclaimed; /* bytes first counted as applied, then handed back as pending */
    uint64_t styles_interned;
    uint64_t hist_pushed;     /* rows archived into the history ring */
    uint64_t hist_evicted;    /* rows dropped from the front by a row or byte cap */
    uint64_t hist_replaced;   /* last archived row copied with its wrap flag cleared */
    uint64_t hist_views;      /* history views built for publications */
    uint64_t styles_rolled;   /* style tables replaced by a fresh one holding only the styles in use */
    uint64_t hist_compacted;  /* archived rows stored compactly while the host retains publications */
    uint64_t hist_compact_saved; /* bytes those rows did not take compared with a full row block */
    uint64_t hist_recycled;   /* evicted row blocks reused for new viewport rows */
    uint64_t hist_loaded;     /* rows installed from the host's archive */
    uint64_t scalars;         /* non-ASCII scalars placed or joined */
    uint64_t scalars_wide;    /* of those, wide glyphs */
    uint64_t joins;           /* scalars that joined the cell before them */
    uint64_t spacers;         /* wide glyphs that wrapped at the right margin */
    uint64_t utf8_pending;    /* partial scalars kept across reads */
    uint64_t links;           /* hyperlink records made */
    uint64_t links_live;      /* hyperlink records alive now (a gauge, process wide) */
    uint64_t csi_finals[128]; /* hand backs of a complete CSI, by final byte */
} vtp_counters;

uint32_t vtp_abi_version(void);
void vtp_set_aux_release(void (*release)(void *));
void vtp_set_aux_retain(void (*retain)(void *));
/* A compact copy of a row asks the host for a retained aux that stands for the same row: the pointer to share, or NULL. */
void vtp_set_aux_share(void *(*share)(vtp_row *));
/* Choose atomic (the default) or plain reference counts and counters. Plain counts are only safe
 * when the host serializes every call that takes an engine, snapshot, row or style table. */
void vtp_set_atomic(int on);

vtp_engine *vtp_new(const vtp_config *config);
void vtp_free(vtp_engine *engine);

/* Replace the viewport and start a fresh style table. rows[i] points at cols * 16 bytes whose pen
 * fields index remap[i] (a table of remap_len[i] style ids from vtp_style_intern); a row with no
 * remap must use pen zero only. aux may be NULL. */
int vtp_load(vtp_engine *engine, const vtp_state *state, const uint8_t *const *rows,
             const uint8_t *wrapped, const uint64_t *identity, void *const *aux,
             const uint32_t *const *remap, const uint32_t *remap_len, const vtp_ext_cell *const *ext,
             const uint32_t *ext_count, const uint32_t *charge, const uint8_t *tabs,
             uint32_t options, uint64_t meta_charge, const vtp_limits *limits);

/* Style table of the engine. Interning before vtp_load fills the table the load will use. */
int32_t vtp_style_intern(vtp_engine *engine, const vtp_style *style); /* id, or -1 when full */
void vtp_style_get(const vtp_styles *styles, uint32_t id, vtp_style *out);
void *vtp_style_aux(const vtp_styles *styles, uint32_t id);
/* Install host data for a style unless another thread did; returns the winner. The table keeps one
 * reference the host passes in. */
void *vtp_style_aux_install(vtp_styles *styles, uint32_t id, void *aux);
void vtp_styles_begin(vtp_engine *engine); /* start a new table that vtp_load will adopt */
void vtp_styles_restore(vtp_engine *engine, vtp_styles *styles); /* restore an earlier table */
vtp_styles *vtp_engine_styles(vtp_engine *engine);

/* Apply a prefix of data; return the number of bytes consumed. With seal set, a read that is
 * consumed in full and changed the picture or cursor seals one publication. Without it the
 * caller seals at the end of its own read, as feed_until and batched reads do. A completed OSC
 * 0, 1 or 2 stops the call with VTP_STOP_TOKEN, after the token's bytes and without sealing. */
size_t vtp_feed(vtp_engine *engine, const uint8_t *data, size_t length, int seal);
uint32_t vtp_last_stop(const vtp_engine *engine);
int vtp_failed(const vtp_engine *engine); /* 1 after an allocation failure */

/* The token behind the last VTP_STOP_TOKEN: its OSC code, the bytes after the first ';', and its
 * terminator (1 BEL, 2 ESC \). The pointer stays valid until the next feed or load. */
int vtp_token(const vtp_engine *engine, uint32_t *code, const uint8_t **data, size_t *length,
              uint32_t *terminator);
/* The host changed what every publication carries besides rows (a title): charge and mark the
 * picture different so the next seal publishes it. */
void vtp_set_meta(vtp_engine *engine, uint64_t meta_charge);
/* The host found that the metadata equals the last publication's: nothing to publish for it. */
void vtp_meta_clean(vtp_engine *engine);

/* The bytes of a sequence the engine has consumed but not finished. Taking them clears the engine's
 * copy and counts them as handed back; the host replays them through its own parser first. */
size_t vtp_pending_length(const vtp_engine *engine);
/* Right after vtp_load: continue the unfinished UTF-8 scalar whose first bytes the host holds. */
int vtp_pending_set(vtp_engine *engine, const uint8_t *bytes, size_t length);
size_t vtp_pending_take(vtp_engine *engine, uint8_t *out, size_t capacity);

/* Seal now if anything changed since the last publication. Returns 1 when sealed. While the host
 * holds publication (synchronized output) nothing seals. */
int vtp_seal(vtp_engine *engine);
/* Seal now even when the picture did not change: the commit of a synchronized update. */
int vtp_seal_force(vtp_engine *engine);
/* Hold or release publication; the host sets it from its synchronized-output state. */
void vtp_hold_set(vtp_engine *engine, int hold);
/* Private modes the engine hands to the host as tokens (CSI ? n h and l with one parameter). own is
 * a bitmap of modes 0..2047; own_sync adds mode 2026. Mode 7 also toggles VTP_OPT_NOWRAP in the
 * engine. Any other private mode stops the feed at the sequence. */
void vtp_modes_set(vtp_engine *engine, const uint8_t *own, size_t length, int own_sync);

uint64_t vtp_serial(const vtp_engine *engine);
/* Running digest over (serial, charge, cursor, pending, scrolled) of every seal; with
 * VTP_OPT_AUDIT it also covers each row's wrap flag, identity and cells. */
uint64_t vtp_digest(const vtp_engine *engine);
/* Copy the charges of the newest publications, oldest first; returns how many were copied. */
size_t vtp_ledger(const vtp_engine *engine, uint64_t *out, size_t capacity);
vtp_snap *vtp_latest(vtp_engine *engine); /* retained reference or NULL */
void vtp_state_get(const vtp_engine *engine, vtp_state *state);
void vtp_counters_get(const vtp_engine *engine, vtp_counters *counters);
/* Process-wide totals over every engine; optionally reset afterwards. */
void vtp_counters_global(vtp_counters *counters, int reset);

/* Current (unsealed) viewport row handle for adoption; valid until the next feed. */
vtp_row *vtp_view_row(vtp_engine *engine, uint32_t y);

/* History. The archive is a ring of shared chunks, so a publication holds a view in a handful of
 * reference counts however many rows it retains. Rows keep the style table of the attach that
 * archived them. */
void vtp_hist_info(const vtp_engine *engine, uint64_t *count, uint64_t *bytes, uint64_t *generation);
void vtp_hist_clear(vtp_engine *engine);
/* Install the host's archive, oldest first, charging each row what the host charges it (zero
 * means the engine's plain row charge). Pens index remap[i] like vtp_load; no row is evicted. The
 * call takes the aux references it is given only when it returns VTP_OK. */
int vtp_hist_load(vtp_engine *engine, uint32_t count, const uint8_t *const *rows,
                  const uint8_t *wrapped, const uint64_t *identity, void *const *aux,
                  const uint32_t *const *remap, const uint32_t *remap_len,
                  const vtp_ext_cell *const *ext, const uint32_t *ext_count,
                  const uint32_t *charge);
/* Right after vtp_load: the host's saved cursor (DECSC), restorable natively when valid. The engine
 * saves and restores cursor, pen, hyperlink and autowrap itself; vtp_saved_get reports a save it
 * made, with the saved hyperlink's object (borrowed, or NULL). link may be NULL. */
void vtp_saved_load(vtp_engine *engine, int valid, uint32_t y, uint32_t x, uint32_t pending, int wrap,
                    const vtp_style *style, const vtp_link_desc *link, int protect, int origin);
int vtp_saved_get(const vtp_engine *engine, uint32_t *y, uint32_t *x, uint32_t *pending, int *wrap,
                  vtp_style *style, int *touched_first, void **link, int *protect, int *origin);
/* The current hyperlink (OSC 8). Set it right after vtp_load and after each OSC 8 token; NULL
 * clears it. Returns 0, or -1 when the record cannot be made (the link then stays cleared). The
 * engine writes every cell with the link, and ESC 7 and ESC 8 save and restore it. */
int vtp_link_set(vtp_engine *engine, const vtp_link_desc *link);
void *vtp_link_get(const vtp_engine *engine); /* the object of the current link, or NULL */
/* Right after vtp_load and the archive load: make the host's last publication the baseline seals
 * compare against. It equals the loaded picture except in the listed rows (copies are installed),
 * and in the cursor, scrolled count and archive generation it names; meta_differs forces the
 * next seal to publish. See the definition. */
int vtp_baseline(vtp_engine *engine, uint32_t count, const uint32_t *ys, const uint8_t *const *rows,
                 const uint8_t *wrapped, const uint64_t *identity,
                 const uint32_t *const *remap, const uint32_t *remap_len,
                 const vtp_ext_cell *const *ext, const uint32_t *ext_count, const uint32_t *charge,
                 const vtp_state *published, int hist_same, int meta_differs);
/* A retained view of the current archive. */
vtp_hview *vtp_hist_view(vtp_engine *engine);
void vtp_hview_retain(vtp_hview *view);
void vtp_hview_release(vtp_hview *view);
/* The host's tuple of Python rows for this view; install it once, as with row aux. */
void *vtp_hview_aux(const vtp_hview *view);
void *vtp_hview_aux_install(vtp_hview *view, void *aux);
uint64_t vtp_hview_count(const vtp_hview *view);
uint64_t vtp_hview_bytes(const vtp_hview *view);
/* Bytes shared with the preceding archive, excluding its newly appended tail. */
uint64_t vtp_hview_shared_bytes(const vtp_hview *view, uint64_t added, uint32_t cols);
uint32_t vtp_hview_chunks(const vtp_hview *view);
/* Rows [*start, *stop) of chunk k, with the table their pens index. */
vtp_row *const *vtp_hview_chunk(const vtp_hview *view, uint32_t k, uint32_t *start, uint32_t *stop,
                                vtp_styles **styles);

void vtp_snap_retain(vtp_snap *snap);
void vtp_snap_release(vtp_snap *snap);
uint32_t vtp_snap_rows(const vtp_snap *snap);
uint64_t vtp_snap_serial(const vtp_snap *snap);
uint64_t vtp_snap_charge(const vtp_snap *snap);
uint64_t vtp_snap_scrolled(const vtp_snap *snap);
void vtp_snap_cursor(const vtp_snap *snap, uint32_t *y, uint32_t *x, uint32_t *pending);
vtp_row *vtp_snap_row(const vtp_snap *snap, uint32_t y);
vtp_styles *vtp_snap_styles(const vtp_snap *snap);
/* A host reference on a style table, so rows a host still holds keep the pens they name. */
void vtp_styles_retain(vtp_styles *styles);
void vtp_styles_release(vtp_styles *styles);
vtp_hview *vtp_snap_hist(const vtp_snap *snap); /* borrowed */

/* Row accessors. The data pointer holds occupied cells only; the rest read as zero. An archived row
 * can be compact (written ASCII cells in a few pen and origin runs, kept while the host retains
 * publications): vtp_row_data returns NULL for it and vtp_row_copy expands it. */
const uint8_t *vtp_row_data(const vtp_row *row, uint32_t *cells);
uint32_t vtp_row_cells(const vtp_row *row);                /* occupied cells */
void vtp_row_copy(const vtp_row *row, uint8_t *out);       /* the occupied cells, 16 bytes each */
const uint8_t *vtp_row_text(const vtp_row *row, uint32_t *length); /* the ASCII of a compact row, or NULL */
uint32_t vtp_row_wrapped(const vtp_row *row);
uint64_t vtp_row_identity(const vtp_row *row);
void vtp_row_metrics(const vtp_row *row, uint32_t *used, uint32_t *written);
void *vtp_row_aux(const vtp_row *row);
void *vtp_row_aux2(const vtp_row *row); /* the archived form, read when the host builds history */
void *vtp_row_aux2_install(vtp_row *row, void *aux);
uint32_t vtp_row_flags(const vtp_row *row);
/* The bytes the host charges this row: 16 + 16 per column plus the UTF-8 of every cell's text. */
uint64_t vtp_row_charge(const vtp_row *row, uint32_t cols);
uint32_t vtp_row_ext_count(const vtp_row *row);
/* Entry i of the row's multi-scalar cells. */
void vtp_row_ext(const vtp_row *row, uint32_t i, uint32_t *col, const uint8_t **text, uint32_t *len);
/* The host's Cell of entry i, shared by every copy of the row; install it once, as with row aux. */
void *vtp_row_ext_cell(const vtp_row *row, uint32_t i);
void *vtp_row_ext_cell_install(vtp_row *row, uint32_t i, void *cell);
/* The hyperlink object of entry i (borrowed), or NULL. */
void *vtp_row_ext_link(const vtp_row *row, uint32_t i);
/* The cluster behind the last graphic when it is longer than one scalar (state.last == -3). */
size_t vtp_last_text(const vtp_engine *engine, const uint8_t **text);
/* Grid.leading (a prepend held for the next scalar): set it right after vtp_load, read it back at adoption. */
int vtp_leading_set(vtp_engine *engine, const uint8_t *bytes, size_t length);
size_t vtp_leading_get(const vtp_engine *engine, const uint8_t **text);
/* Install host data on an immutable row unless another thread did; returns the winner. The row
 * keeps the reference the host passes in when it wins, and the host keeps it when it loses. */
void *vtp_row_aux_install(vtp_row *row, void *aux);
void vtp_row_retain(vtp_row *row);
void vtp_row_release(vtp_row *row);

#ifdef __cplusplus
}
#endif
#endif
