/* SPDX-License-Identifier: MIT
 *
 * CPython shim over the libvt packed engine C ABI (libvtengine). The shim owns no engine logic:
 * it converts arguments, calls the plain C functions and wraps results. The same functions are
 * callable from ctypes and cffi through the shared library.
 *
 * Free-threading. The module declares Py_MOD_GIL_NOT_USED. One Engine object serializes its own
 * methods with a mutex (PyMutex on CPython 3.13 and later; before 3.13 the GIL serializes them).
 * Snapshots, rows and style tables are immutable and reference counted atomically, so any thread
 * may read a Snapshot while another thread feeds its Engine. Python objects cached on rows and
 * styles are installed with a compare-and-swap, so racing readers agree on one object.
 */
#define PY_SSIZE_T_CLEAN
#include <Python.h>
#ifndef _WIN32
#include <time.h>
#endif
#include <stdint.h>
#include <string.h>
#ifdef _WIN32
#include <windows.h>
#else
#include <unistd.h>
#endif

#include "vtengine.h"

#if defined(Py_GIL_DISABLED) && PY_VERSION_HEX >= 0x030d0000
#define ENGINE_MUTEX PyMutex mu;
#define ENGINE_LOCK(o) PyMutex_Lock(&(o)->mu)
#define ENGINE_UNLOCK(o) PyMutex_Unlock(&(o)->mu)
#else
#define ENGINE_MUTEX
#define ENGINE_LOCK(o) ((void)0)
#define ENGINE_UNLOCK(o) ((void)0)
#endif

typedef struct {
    PyObject_HEAD
    ENGINE_MUTEX
    vtp_engine *engine;
    uint32_t rows, cols;
    uint64_t drained;
    /* Read gate. A read that spans several calls keeps `busy` until its last call; a restore on
     * another thread claims the engine only between reads, and a feed that finds it claimed
     * does nothing and says so. Both flags are guarded by the engine mutex (the GIL before 3.13). */
    int busy, claimed;
    unsigned long owner;
} EngineObject;

/* What feed and apply return when a restore claimed the engine: no byte was applied. */
#define ENGINE_CLAIMED INT64_MIN

typedef struct {
    PyObject_HEAD
    vtp_snap *snap;
    uint32_t cols;
} SnapObject;

typedef struct {
    PyObject_HEAD
    vtp_hview *view;
    uint32_t cols;
} HistObject;

static PyTypeObject EngineType;
static PyTypeObject SnapType;
static PyTypeObject HistType;

static void aux_decref(void *aux) { Py_DECREF((PyObject *)aux); }
static void aux_incref(void *aux) { Py_INCREF((PyObject *)aux); }

/* ---- what bind() resolves ----------------------------------------------------------------- */

/* The classes, factories and slot layouts the handle path uses, resolved once by bind() and published
 * as one immutable block through an atomic pointer, so a reader on another thread sees either none
 * of it or all of it. A repeated bind with the same classes reuses the block. A change of classes
 * keeps the old block alive for the lifetime of the process because readers can still hold it. */
#define HB_SLOTS 8
#define RUN_FIELDS 5
#define STYLE_FIELDS 12

typedef struct {
    PyTypeObject *type; /* exactly libvt.style.Style */
    Py_ssize_t off[STYLE_FIELDS];
    PyObject *rgb, *indexed;
    PyObject *ansi[16];
    PyObject *underline[6];
    PyObject *indexed_made[256]; /* filled on first use; a racing thread keeps the winner */
} StyleKit;

typedef struct {
    PyObject *row_type, *run_type, *style_factory, *cell_factory;
    int row_fast; /* the PackedRow slots can be written directly */
    Py_ssize_t row_off[HB_SLOTS];
    int run_fast; /* exactly libvt.frame.Run, in its declared layout */
    Py_ssize_t run_off[RUN_FIELDS];
    StyleKit *style; /* NULL: Style objects come from style_factory */
    PyObject *compress; /* zlib.compress, as PackedCells.archive calls it; NULL if unavailable */
} Bound;

static Bound *bound_state;
static inline const Bound *bound_get(void) { return __atomic_load_n(&bound_state, __ATOMIC_ACQUIRE); }

/* Executed-path counters, bumped atomically so free-threaded readers agree. */
static uint64_t ctr_styles_c, ctr_styles_py;

/* ---- styles and rows -------------------------------------------------------------------- */

static PyObject *kit_indexed(StyleKit *k, uint32_t index) {
    PyObject *known = __atomic_load_n(&k->indexed_made[index], __ATOMIC_ACQUIRE);
    if (known != NULL)
        return Py_NewRef(known);
    PyObject *value = PyLong_FromUnsignedLong(index);
    PyObject *made = value != NULL ? PyObject_CallOneArg(k->indexed, value) : NULL;
    Py_XDECREF(value);
    if (made == NULL)
        return NULL;
    PyObject *expected = NULL;
    Py_INCREF(made); /* the kit's reference, kept only if this thread wins */
    if (__atomic_compare_exchange_n(&k->indexed_made[index], &expected, made, 0, __ATOMIC_ACQ_REL,
                                    __ATOMIC_ACQUIRE))
        return made;
    Py_DECREF(made);
    Py_DECREF(made);
    return Py_NewRef(expected);
}

/* The color a packed key stands for (kind << 24 | value), as _native_engine._color builds it. Returns
 * NULL with no error set when the key is one Python would refuse, so the caller falls back to the
 * factory and Python raises its own error. */
static PyObject *kit_color(StyleKit *k, uint32_t key) {
    const uint32_t kind = key >> 24, value = key & 0xFFFFFFu;
    if (kind == 0)
        Py_RETURN_NONE;
    if (kind == 1)
        return value < 16 ? Py_NewRef(k->ansi[value]) : NULL;
    if (kind == 2)
        return value < 256 ? kit_indexed(k, value) : NULL;
    PyObject *channels = Py_BuildValue("(III)", value >> 16, (value >> 8) & 255u, value & 255u);
    PyObject *args = channels != NULL ? PyTuple_Pack(1, channels) : NULL;
    Py_XDECREF(channels);
    if (args == NULL)
        return NULL;
    /* What RGB.__new__ ends in: tuple.__new__(RGB, (r, g, b)). */
    PyObject *rgb = PyTuple_Type.tp_new((PyTypeObject *)k->rgb, args, NULL);
    Py_DECREF(args);
    return rgb;
}

/* Once bind() has verified the class, fill the Style slots with the same values as
 * _native_engine._style. The Python factory handles other layouts and validates unknown values. */
static PyObject *style_make(const vtp_style *s, PyObject *style_factory) {
    const Bound *b = bound_get();
    StyleKit *k = b != NULL ? b->style : NULL;
    if (k != NULL && (s->attrs & 7u) <= 5u) {
        PyObject *f[STYLE_FIELDS] = {NULL};
        f[0] = kit_color(k, s->fg);
        f[1] = f[0] != NULL ? kit_color(k, s->bg) : NULL;
        f[2] = Py_NewRef(k->underline[s->attrs & 7u]);
        f[3] = f[1] != NULL ? kit_color(k, s->underline_color) : NULL;
        for (int i = 0; i < 8; i++)
            f[4 + i] = Py_NewRef((s->attrs & (1u << (8 + i))) ? Py_True : Py_False);
        PyObject *made = NULL;
        if (f[3] != NULL && (made = k->type->tp_alloc(k->type, 0)) != NULL) {
            for (int i = 0; i < STYLE_FIELDS; i++)
                *(PyObject **)((char *)made + k->off[i]) = f[i]; /* the object takes our references */
            __atomic_fetch_add(&ctr_styles_c, 1, __ATOMIC_RELAXED);
            return made;
        }
        for (int i = 0; i < STYLE_FIELDS; i++)
            Py_XDECREF(f[i]);
        if (PyErr_Occurred())
            return NULL;
    }
    if (style_factory == NULL && b != NULL)
        style_factory = b->style_factory;
    __atomic_fetch_add(&ctr_styles_py, 1, __ATOMIC_RELAXED);
    return PyObject_CallFunction(style_factory, "IIII", s->fg, s->bg, s->underline_color, s->attrs);
}

/* The Style object for a table entry, built once and shared by every row. */
static PyObject *style_object(vtp_styles *table, uint32_t id, PyObject *style_factory) {
    PyObject *known = (PyObject *)vtp_style_aux(table, id);
    if (known != NULL) {
        Py_INCREF(known);
        return known;
    }
    vtp_style s;
    vtp_style_get(table, id, &s);
    PyObject *made = style_make(&s, style_factory);
    if (made == NULL)
        return NULL;
    Py_INCREF(made); /* the table's reference, kept only if this thread wins the install */
    PyObject *winner = (PyObject *)vtp_style_aux_install(table, id, made);
    if (winner == made)
        return made;
    Py_DECREF(made);
    Py_DECREF(made);
    Py_INCREF(winner);
    return winner;
}

/* The Cell a multi-scalar entry stands for, made once through cell_factory. */
static PyObject *ext_cell(vtp_row *row, uint32_t i, vtp_styles *table, PyObject *style_factory,
                          PyObject *cell_factory, uint32_t *col_out) {
    uint32_t col, len;
    const uint8_t *text;
    vtp_row_ext(row, i, &col, &text, &len);
    *col_out = col;
    PyObject *known = (PyObject *)vtp_row_ext_cell(row, i);
    if (known != NULL) {
        Py_INCREF(known);
        return known;
    }
    uint32_t cells = 0;
    const uint8_t *data = vtp_row_data(row, &cells);
    uint32_t word, pen;
    int64_t origin;
    memcpy(&word, data + (size_t)col * VTP_COLUMN, 4);
    memcpy(&pen, data + (size_t)col * VTP_COLUMN + 4, 4);
    memcpy(&origin, data + (size_t)col * VTP_COLUMN + 8, 8);
    PyObject *str = PyUnicode_DecodeUTF8((const char *)text, (Py_ssize_t)len, "strict");
    PyObject *style = str != NULL ? style_object(table, pen, style_factory) : NULL;
    PyObject *link = (PyObject *)vtp_row_ext_link(row, i);
    PyObject *cell = NULL;
    if (style != NULL)
        cell = PyObject_CallFunction(cell_factory, "OIOOOLO", str, (word >> 21) & 3u, style,
                                     (word & (1u << 23)) ? Py_True : Py_False,
                                     (word & (1u << 24)) ? Py_True : Py_False, (long long)origin,
                                     link != NULL ? link : Py_None);
    Py_XDECREF(str);
    Py_XDECREF(style);
    if (cell == NULL)
        return NULL;
    Py_INCREF(cell); /* the entry's reference, kept only if this thread wins the install */
    PyObject *winner = (PyObject *)vtp_row_ext_cell_install(row, i, cell);
    if (winner == cell)
        return cell;
    Py_DECREF(cell);
    Py_DECREF(cell);
    Py_INCREF(winner);
    return winner;
}

/* Materialize the packed bytes, the row palette and the extras dict of one native row.
 * Only the read paths that need them call this (.cells, equality, checkpoint export, crop,
 * reflow); a row handle never does it for runs, text or metrics. Returns 0 or -1. */
static int materialize_row(vtp_row *row, vtp_styles *table, uint32_t cols, PyObject *style_factory,
                           PyObject *cell_factory, PyObject **bytes_out, PyObject **styles_out,
                           PyObject **extras_out) {
    const uint32_t cells = vtp_row_cells(row);
    PyObject *bytes = PyBytes_FromStringAndSize(NULL, (Py_ssize_t)cols * VTP_COLUMN);
    PyObject *extras = NULL;
    uint32_t *gids = NULL;
    uint32_t ngids = 1;
    PyObject *styles = NULL;
    if (bytes == NULL)
        return -1;
    uint8_t *out = (uint8_t *)PyBytes_AS_STRING(bytes);
    vtp_row_copy(row, out);
    memset(out + (size_t)cells * VTP_COLUMN, 0, (size_t)(cols - cells) * VTP_COLUMN);

    /* A multi-scalar cell keeps only a marker in the packed bytes; its Cell lives in extras. */
    const uint32_t nexts = vtp_row_ext_count(row);
    if (nexts) {
        extras = PyDict_New();
        if (extras == NULL)
            goto fail;
        for (uint32_t i = 0; i < nexts; i++) {
            uint32_t col;
            PyObject *cell = ext_cell(row, i, table, style_factory, cell_factory, &col);
            if (cell == NULL)
                goto fail;
            PyObject *key = PyLong_FromUnsignedLong(col);
            const int status = key != NULL ? PyDict_SetItem(extras, key, cell) : -1;
            Py_XDECREF(key);
            Py_DECREF(cell);
            if (status < 0)
                goto fail;
            uint8_t *slot = out + (size_t)col * VTP_COLUMN;
            memset(slot, 0, VTP_COLUMN);
            const uint32_t marker = 1u << 25;
            memcpy(slot, &marker, 4);
        }
    }

    /* Pens are engine-wide ids; a Python row carries a small palette of its own. */
    uint32_t any = 0;
    for (uint32_t i = 0; i < cells; i++) {
        uint32_t pen;
        memcpy(&pen, out + (size_t)i * VTP_COLUMN + 4, 4);
        any |= pen;
    }
    if (any == 0) {
        PyObject *plain = style_object(table, 0, style_factory);
        if (plain == NULL)
            goto fail;
        styles = PyTuple_Pack(1, plain);
        Py_DECREF(plain);
    } else {
        gids = PyMem_Malloc(sizeof *gids * ((size_t)cells + 1));
        uint32_t cap = 1;
        while (cap < 2 * (cells + 1))
            cap <<= 1;
        uint32_t *probe = PyMem_Calloc(cap, sizeof *probe); /* local index + 1, zero is empty */
        if (gids == NULL || probe == NULL) {
            PyMem_Free(probe);
            PyErr_NoMemory();
            goto fail;
        }
        gids[0] = 0;
        for (uint32_t i = 0; i < cells; i++) {
            uint32_t pen;
            uint8_t *cell = out + (size_t)i * VTP_COLUMN + 4;
            memcpy(&pen, cell, 4);
            if (pen == 0)
                continue;
            uint32_t h = (pen * 0x9e3779b1u) & (cap - 1);
            uint32_t local = 0;
            while (probe[h]) {
                if (gids[probe[h] - 1] == pen) {
                    local = probe[h] - 1;
                    break;
                }
                h = (h + 1) & (cap - 1);
            }
            if (local == 0) {
                local = ngids++;
                gids[local] = pen;
                probe[h] = local + 1;
            }
            memcpy(cell, &local, 4);
        }
        PyMem_Free(probe);
        styles = PyTuple_New(ngids);
        if (styles == NULL)
            goto fail;
        for (uint32_t k = 0; k < ngids; k++) {
            PyObject *style = style_object(table, gids[k], style_factory);
            if (style == NULL) {
                Py_DECREF(styles);
                styles = NULL;
                goto fail;
            }
            PyTuple_SET_ITEM(styles, k, style);
        }
    }
    if (styles == NULL)
        goto fail;
    PyMem_Free(gids);
    *bytes_out = bytes;
    *styles_out = styles;
    *extras_out = extras;
    return 0;
fail:
    PyMem_Free(gids);
    Py_XDECREF(extras);
    Py_DECREF(bytes);
    return -1;
}

/* ---- Snapshot --------------------------------------------------------------------------- */

static PyObject *wrap_snapshot(vtp_snap *snap, uint32_t cols) {
    if (snap == NULL)
        Py_RETURN_NONE;
    SnapObject *obj = PyObject_New(SnapObject, &SnapType);
    if (obj == NULL) {
        vtp_snap_release(snap);
        return NULL;
    }
    obj->snap = snap; /* consumes the retained reference */
    obj->cols = cols;
    return (PyObject *)obj;
}

static void snap_dealloc(SnapObject *self) {
    if (self->snap != NULL)
        vtp_snap_release(self->snap);
    PyObject_Free(self);
}

/* Rows of a sealed snapshot are lazy handles on its immutable native rows. */
static PyObject *handle_row(vtp_row *row, vtp_styles *table, uint32_t cols, int archived);

static PyObject *snap_rows(SnapObject *self, PyObject *Py_UNUSED(ignored)) {
    const uint32_t n = vtp_snap_rows(self->snap);
    vtp_styles *table = vtp_snap_styles(self->snap);
    PyObject *out = PyTuple_New(n);
    if (out == NULL)
        return NULL;
    for (uint32_t y = 0; y < n; y++) {
        PyObject *item = handle_row(vtp_snap_row(self->snap, y), table, self->cols, 0);
        if (item == NULL) {
            Py_DECREF(out);
            return NULL;
        }
        PyTuple_SET_ITEM(out, y, item);
    }
    return out;
}

/* The written text of every row, as Frame.lines reads it: cells up to the last written column. */
static PyObject *row_text(vtp_row *row, uint32_t written) {
    uint32_t cells = 0;
    const uint8_t *data = vtp_row_data(row, &cells);
    if (data == NULL) {
        /* A compact row keeps its ASCII text apart from its cells. */
        const uint8_t *text = vtp_row_text(row, &cells);
        PyObject *line = PyUnicode_New(written, 127);
        if (line == NULL)
            return NULL;
        memcpy(PyUnicode_1BYTE_DATA(line), text, written);
        return line;
    }
    if (!(vtp_row_flags(row) & VTP_ROW_UNI)) {
        PyObject *line = PyUnicode_New(written, 127);
        if (line == NULL)
            return NULL;
        Py_UCS1 *dst = PyUnicode_1BYTE_DATA(line);
        for (uint32_t i = 0; i < written; i++) {
            uint32_t word;
            memcpy(&word, data + (size_t)i * VTP_COLUMN, 4);
            dst[i] = (Py_UCS1)((word & 0x7fu) ^ 32u);
        }
        return line;
    }
    const uint32_t nexts = vtp_row_ext_count(row);
    Py_UCS4 *buf = PyMem_Malloc(sizeof *buf * ((size_t)written + (size_t)nexts * VTP_EXT_TEXT + 1));
    if (buf == NULL)
        return PyErr_NoMemory();
    size_t n = 0;
    for (uint32_t i = 0; i < written; i++) {
        uint32_t word;
        memcpy(&word, data + (size_t)i * VTP_COLUMN, 4);
        if (word & (1u << 25)) {
            for (uint32_t k = 0; k < nexts; k++) {
                uint32_t col, len;
                const uint8_t *text;
                vtp_row_ext(row, k, &col, &text, &len);
                if (col != i)
                    continue;
                PyObject *part = PyUnicode_DecodeUTF8((const char *)text, (Py_ssize_t)len, "strict");
                if (part == NULL) {
                    PyMem_Free(buf);
                    return NULL;
                }
                for (Py_ssize_t m = 0; m < PyUnicode_GET_LENGTH(part); m++)
                    buf[n++] = PyUnicode_READ_CHAR(part, m);
                Py_DECREF(part);
            }
            continue;
        }
        const uint32_t code = word & 0x1fffffu;
        if (code != 0x110000u)
            buf[n++] = code ^ 32u;
    }
    PyObject *line = PyUnicode_FromKindAndData(PyUnicode_4BYTE_KIND, buf, (Py_ssize_t)n);
    PyMem_Free(buf);
    return line;
}

static PyObject *snap_lines(SnapObject *self, PyObject *Py_UNUSED(ignored)) {
    const uint32_t n = vtp_snap_rows(self->snap);
    PyObject *out = PyTuple_New(n);
    if (out == NULL)
        return NULL;
    for (uint32_t y = 0; y < n; y++) {
        vtp_row *row = vtp_snap_row(self->snap, y);
        uint32_t used = 0, written = 0;
        vtp_row_metrics(row, &used, &written);
        PyObject *line = row_text(row, written);
        if (line == NULL) {
            Py_DECREF(out);
            return NULL;
        }
        PyTuple_SET_ITEM(out, y, line);
    }
    return out;
}

/* Python rows for every archived row of a view, oldest first, built once per row block. */
static PyObject *history_rows(vtp_hview *view, uint32_t cols) {
    const uint64_t total = vtp_hview_count(view);
    if (view != NULL) {
        PyObject *known = (PyObject *)vtp_hview_aux(view);
        if (known != NULL) {
            Py_INCREF(known);
            return known;
        }
    }
    PyObject *out = PyTuple_New((Py_ssize_t)total);
    if (out == NULL)
        return NULL;
    Py_ssize_t at = 0;
    for (uint32_t k = 0; k < vtp_hview_chunks(view); k++) {
        uint32_t start, stop;
        vtp_styles *table;
        vtp_row *const *rows = vtp_hview_chunk(view, k, &start, &stop, &table);
        for (uint32_t i = start; i < stop; i++) {
            PyObject *item = handle_row(rows[i], table, cols, 1);
            if (item == NULL) {
                Py_DECREF(out);
                return NULL;
            }
            PyTuple_SET_ITEM(out, at++, item);
        }
    }
    if (view == NULL)
        return out;
    Py_INCREF(out); /* the view's reference, kept only if this thread wins the install */
    PyObject *winner = (PyObject *)vtp_hview_aux_install(view, out);
    if (winner == out)
        return out;
    Py_DECREF(out);
    Py_DECREF(out);
    Py_INCREF(winner);
    return winner;
}

static PyObject *snap_history(SnapObject *self, PyObject *Py_UNUSED(ignored)) {
    return history_rows(vtp_snap_hist(self->snap), self->cols);
}

static PyObject *snap_shared_history_bytes(SnapObject *self, PyObject *arg) {
    unsigned long long added = PyLong_AsUnsignedLongLong(arg);
    if (PyErr_Occurred())
        return NULL;
    return PyLong_FromUnsignedLongLong(
        vtp_hview_shared_bytes(vtp_snap_hist(self->snap), added, self->cols));
}

static PyObject *snap_hist_count(SnapObject *self, void *closure) {
    (void)closure;
    return PyLong_FromUnsignedLongLong(vtp_hview_count(vtp_snap_hist(self->snap)));
}

static PyObject *snap_cursor(SnapObject *self, void *closure) {
    (void)closure;
    uint32_t y, x, pending;
    vtp_snap_cursor(self->snap, &y, &x, &pending);
    return Py_BuildValue("(IIO)", y, x, pending ? Py_True : Py_False);
}

static PyObject *snap_serial(SnapObject *self, void *closure) {
    (void)closure;
    return PyLong_FromUnsignedLongLong(vtp_snap_serial(self->snap));
}

static PyObject *snap_charge(SnapObject *self, void *closure) {
    (void)closure;
    return PyLong_FromUnsignedLongLong(vtp_snap_charge(self->snap));
}

static PyObject *snap_scrolled(SnapObject *self, void *closure) {
    (void)closure;
    return PyLong_FromUnsignedLongLong(vtp_snap_scrolled(self->snap));
}

static PyObject *snap_nrows(SnapObject *self, void *closure) {
    (void)closure;
    return PyLong_FromUnsignedLong(vtp_snap_rows(self->snap));
}

static PyMethodDef snap_methods[] = {
    {"rows", (PyCFunction)snap_rows, METH_NOARGS,
     "Return the row objects, creating each at most once."},
    {"lines", (PyCFunction)snap_lines, METH_NOARGS, "Return the written text of every row."},
    {"shared_history_bytes", (PyCFunction)snap_shared_history_bytes, METH_O,
     "Return archived bytes shared with the preceding publication."},
    {"history", (PyCFunction)snap_history, METH_NOARGS, "Return the archived rows, oldest first."},
    {NULL, NULL, 0, NULL},
};

static PyGetSetDef snap_getset[] = {
    {"cursor", (getter)snap_cursor, NULL, NULL, NULL},
    {"serial", (getter)snap_serial, NULL, NULL, NULL},
    {"charge", (getter)snap_charge, NULL, NULL, NULL},
    {"scrolled", (getter)snap_scrolled, NULL, NULL, NULL},
    {"nrows", (getter)snap_nrows, NULL, NULL, NULL},
    {"hist_count", (getter)snap_hist_count, NULL, NULL, NULL},
    {NULL, NULL, NULL, NULL, NULL},
};

static PyTypeObject SnapType = {
    PyVarObject_HEAD_INIT(NULL, 0)
    .tp_name = "_vtengine.Snapshot",
    .tp_basicsize = sizeof(SnapObject),
    .tp_flags = Py_TPFLAGS_DEFAULT,
    .tp_dealloc = (destructor)snap_dealloc,
    .tp_methods = snap_methods,
    .tp_getset = snap_getset,
};

/* ---- History view ----------------------------------------------------------------------- */

static void hist_dealloc(HistObject *self) {
    vtp_hview_release(self->view);
    PyObject_Free(self);
}

static PyObject *hist_rows_method(HistObject *self, PyObject *Py_UNUSED(ignored)) {
    return history_rows(self->view, self->cols);
}

static PyObject *hist_count_get(HistObject *self, void *closure) {
    (void)closure;
    return PyLong_FromUnsignedLongLong(vtp_hview_count(self->view));
}

static PyObject *hist_bytes_get(HistObject *self, void *closure) {
    (void)closure;
    return PyLong_FromUnsignedLongLong(vtp_hview_bytes(self->view));
}

static PyMethodDef hist_methods[] = {
    {"rows", (PyCFunction)hist_rows_method, METH_NOARGS, "Return the archived rows, oldest first."},
    {NULL, NULL, 0, NULL},
};

static PyGetSetDef hist_getset[] = {
    {"count", (getter)hist_count_get, NULL, NULL, NULL},
    {"bytes", (getter)hist_bytes_get, NULL, NULL, NULL},
    {NULL, NULL, NULL, NULL, NULL},
};

static PyTypeObject HistType = {
    PyVarObject_HEAD_INIT(NULL, 0)
    .tp_name = "_vtengine.History",
    .tp_basicsize = sizeof(HistObject),
    .tp_flags = Py_TPFLAGS_DEFAULT,
    .tp_dealloc = (destructor)hist_dealloc,
    .tp_methods = hist_methods,
    .tp_getset = hist_getset,
};

/* ---- Engine ----------------------------------------------------------------------------- */

static int engine_init(EngineObject *self, PyObject *args, PyObject *kw) {
    static char *names[] = {"rows", "cols", "strategy", "options", "meta_charge", NULL};
    vtp_config cfg = {0};
    unsigned long long meta = 0;
    if (!PyArg_ParseTupleAndKeywords(args, kw, "II|IIK", names, &cfg.rows, &cfg.cols,
                                     &cfg.strategy, &cfg.options, &meta))
        return -1;
    cfg.meta_charge = meta;
    if (self->engine != NULL) {
        vtp_free(self->engine);
        self->engine = NULL;
    }
    self->engine = vtp_new(&cfg);
    if (self->engine == NULL) {
        PyErr_SetString(PyExc_ValueError, "engine admission failed (geometry, strategy or endianness)");
        return -1;
    }
    self->rows = cfg.rows;
    self->cols = cfg.cols;
    self->drained = 0;
    return 0;
}

static void engine_dealloc(EngineObject *self) {
    if (self->engine != NULL)
        vtp_free(self->engine);
    Py_TYPE(self)->tp_free((PyObject *)self);
}

static int need_engine(EngineObject *self) {
    if (self->engine == NULL) {
        PyErr_SetString(PyExc_RuntimeError, "engine is not initialized");
        return 0;
    }
    return 1;
}

/* A host style key is (foreground, background, underline color, attributes). */
static int intern_key(EngineObject *self, PyObject *key, int32_t *id) {
    vtp_style s;
    if (!PyArg_ParseTuple(key, "IIII", &s.fg, &s.bg, &s.underline_color, &s.attrs))
        return -1;
    *id = vtp_style_intern(self->engine, &s);
    if (*id < 0) {
        PyErr_SetString(PyExc_ValueError, "style table is full");
        return -1;
    }
    return 0;
}

/* The engine's description of a Hyperlink: its object and the UTF-8 of its uri and id. The strings
 * belong to the Hyperlink, which the host's tuples keep alive while the engine copies them. */
static int link_desc(PyObject *link, vtp_link_desc *out) {
    PyObject *uri = PyObject_GetAttrString(link, "uri");
    PyObject *id = uri != NULL ? PyObject_GetAttrString(link, "id") : NULL;
    int status = -1;
    if (id != NULL && PyUnicode_Check(uri) && (id == Py_None || PyUnicode_Check(id))) {
        Py_ssize_t uri_len, id_len = 0;
        const char *uri_utf8 = PyUnicode_AsUTF8AndSize(uri, &uri_len);
        const char *id_utf8 = id == Py_None ? NULL : PyUnicode_AsUTF8AndSize(id, &id_len);
        if (uri_utf8 != NULL && (id == Py_None || id_utf8 != NULL)) {
            out->object = link;
            out->uri = (const uint8_t *)uri_utf8;
            out->uri_len = (uint32_t)uri_len;
            out->id = (const uint8_t *)id_utf8;
            out->id_len = (uint32_t)id_len;
            status = 0;
        }
    } else if (!PyErr_Occurred()) {
        PyErr_SetString(PyExc_TypeError, "a link needs a str uri and a str or None id");
    }
    Py_XDECREF(uri);
    Py_XDECREF(id);
    return status;
}

/* One row's cells that live in the side table: a list of (col, text, role, written, protected,
 * origin, style[, cell[, link]]). */
static int parse_ext_row(EngineObject *self, PyObject *item, vtp_ext_cell **cells, uint32_t *count) {
    *cells = NULL;
    *count = 0;
    if (item == Py_None)
        return 0;
    const Py_ssize_t n = PyList_Size(item);
    if (n < 0)
        return -1;
    if (n == 0)
        return 0;
    /* The cells, then one link description for each, in one block. */
    vtp_ext_cell *out = PyMem_Calloc((size_t)n, sizeof *out + sizeof(vtp_link_desc));
    if (out == NULL) {
        PyErr_NoMemory();
        return -1;
    }
    vtp_link_desc *descs = (vtp_link_desc *)(void *)(out + n);
    for (Py_ssize_t i = 0; i < n; i++) {
        PyObject *entry = PyList_GET_ITEM(item, i);
        unsigned int col, role;
        PyObject *text, *key, *cell_object = Py_None, *link_object = Py_None;
        int written, protected_;
        long long origin;
        if (!PyArg_ParseTuple(entry, "IUIppLO|OO", &col, &text, &role, &written, &protected_, &origin,
                              &key, &cell_object, &link_object)) {
            PyMem_Free(out);
            return -1;
        }
        Py_ssize_t length;
        const char *utf8 = PyUnicode_AsUTF8AndSize(text, &length);
        int32_t id;
        if (utf8 == NULL || intern_key(self, key, &id) < 0) {
            PyMem_Free(out);
            return -1;
        }
        out[i].col = col;
        out[i].role = role;
        out[i].flags = (written ? 1u : 0u) | (protected_ ? 2u : 0u);
        out[i].pen = (uint32_t)id;
        out[i].origin = origin;
        out[i].len = (uint32_t)length;
        out[i].text = (const uint8_t *)utf8;
        out[i].cell = cell_object == Py_None ? NULL : cell_object;
        if (link_object != Py_None) {
            if (link_desc(link_object, &descs[i]) < 0) {
                PyMem_Free(out);
                return -1;
            }
            out[i].link = &descs[i];
        }
    }
    *cells = out;
    *count = (uint32_t)n;
    return 0;
}

static PyObject *engine_load(EngineObject *self, PyObject *args) {
    PyObject *row_list, *wrapped_list, *identity_list, *aux_list, *state_tuple, *palette_list;
    PyObject *limits_tuple, *pen_key, *ext_list, *charge_list;
    Py_buffer tabs = {0};
    unsigned int options;
    unsigned long long meta;
    if (!PyArg_ParseTuple(args, "OOOOOy*IKOOOOO", &row_list, &wrapped_list, &identity_list, &aux_list,
                          &state_tuple, &tabs, &options, &meta, &limits_tuple, &palette_list,
                          &pen_key, &ext_list, &charge_list))
        return NULL;
    PyObject *result = NULL;
    const uint32_t n = self->rows;
    const uint8_t **rows = NULL;
    uint8_t *wrapped = NULL;
    uint64_t *identity = NULL;
    void **aux = NULL;
    Py_buffer *views = NULL;
    uint32_t **remap = NULL;
    uint32_t *remap_len = NULL;
    vtp_ext_cell **exts = NULL;
    uint32_t *ext_counts = NULL;
    uint32_t *charges = NULL;
    uint32_t held = 0;
    int engaged = 0;
    ENGINE_LOCK(self);
    if (!need_engine(self))
        goto done;
    if (PyList_Size(row_list) != (Py_ssize_t)n || PyList_Size(wrapped_list) != (Py_ssize_t)n ||
        PyList_Size(identity_list) != (Py_ssize_t)n || PyList_Size(aux_list) != (Py_ssize_t)n ||
        PyList_Size(palette_list) != (Py_ssize_t)n || tabs.len != (Py_ssize_t)self->cols) {
        PyErr_SetString(PyExc_ValueError, "load needs one entry per row and one tab flag per column");
        goto done;
    }
    rows = PyMem_Calloc(n, sizeof *rows);
    wrapped = PyMem_Calloc(n, 1);
    identity = PyMem_Calloc(n, sizeof *identity);
    aux = PyMem_Calloc(n, sizeof *aux);
    views = PyMem_Calloc(n, sizeof *views);
    remap = PyMem_Calloc(n, sizeof *remap);
    remap_len = PyMem_Calloc(n, sizeof *remap_len);
    exts = PyMem_Calloc(n, sizeof *exts);
    ext_counts = PyMem_Calloc(n, sizeof *ext_counts);
    charges = PyMem_Calloc(n, sizeof *charges);
    if (!rows || !wrapped || !identity || !aux || !views || !remap || !remap_len || !exts ||
        !ext_counts || !charges) {
        PyErr_NoMemory();
        goto done;
    }
    if (PyList_Size(ext_list) != (Py_ssize_t)n || PyList_Size(charge_list) != (Py_ssize_t)n) {
        PyErr_SetString(PyExc_ValueError, "load needs one extension list and charge per row");
        goto done;
    }
    vtp_limits limits = {0};
    unsigned long long osc, dcs, apc, hist_rows, hist_bytes, max_grapheme;
    unsigned int repeat, uni;
    unsigned int style_cap = 0;
    if (!PyArg_ParseTuple(limits_tuple, "KKKIKKKI|I", &osc, &dcs, &apc, &repeat, &hist_rows,
                          &hist_bytes, &max_grapheme, &uni, &style_cap))
        goto done;
    limits.hist_rows = hist_rows;
    limits.hist_bytes = hist_bytes;
    limits.max_grapheme = max_grapheme;
    limits.uni = uni;
    limits.style_cap = style_cap;
    limits.max_osc = osc;
    limits.max_dcs = dcs;
    limits.max_apc = apc;
    limits.max_repeat = repeat;

    /* A fresh style table for this attach; the pen and every row palette intern into it. */
    vtp_styles_begin(self->engine);
    if (vtp_failed(self->engine)) {
        PyErr_NoMemory();
        goto done;
    }
    int32_t pen_id;
    if (intern_key(self, pen_key, &pen_id) < 0)
        goto done;
    for (uint32_t y = 0; y < n; y++) {
        if (PyObject_GetBuffer(PyList_GET_ITEM(row_list, y), &views[y], PyBUF_SIMPLE) < 0)
            goto done;
        held++;
        if (views[y].len != (Py_ssize_t)self->cols * VTP_COLUMN) {
            PyErr_SetString(PyExc_ValueError, "row has the wrong byte length");
            goto done;
        }
        rows[y] = views[y].buf;
        wrapped[y] = (uint8_t)PyObject_IsTrue(PyList_GET_ITEM(wrapped_list, y));
        identity[y] = PyLong_AsUnsignedLongLong(PyList_GET_ITEM(identity_list, y));
        if (identity[y] == (uint64_t)-1 && PyErr_Occurred())
            goto done;
        PyObject *item = PyList_GET_ITEM(aux_list, y);
        aux[y] = item == Py_None ? NULL : item;
        PyObject *palette = PyList_GET_ITEM(palette_list, y);
        if (palette != Py_None) {
            const Py_ssize_t count = PyTuple_Size(palette);
            if (count < 0)
                goto done;
            remap[y] = PyMem_Calloc((size_t)count + 1, sizeof(uint32_t));
            if (remap[y] == NULL) {
                PyErr_NoMemory();
                goto done;
            }
            remap_len[y] = (uint32_t)count;
            for (Py_ssize_t k = 0; k < count; k++) {
                int32_t id;
                if (intern_key(self, PyTuple_GET_ITEM(palette, k), &id) < 0)
                    goto done;
                remap[y][k] = (uint32_t)id;
            }
        }
        if (parse_ext_row(self, PyList_GET_ITEM(ext_list, y), &exts[y], &ext_counts[y]) < 0)
            goto done;
        const unsigned long c = PyLong_AsUnsignedLong(PyList_GET_ITEM(charge_list, y));
        if (c == (unsigned long)-1 && PyErr_Occurred())
            goto done;
        charges[y] = (uint32_t)c;
    }
    vtp_state st = {0};
    unsigned long long glyph, sequence, scrolled;
    int pending, last;
    if (!PyArg_ParseTuple(state_tuple, "IIpIIiKKKII", &st.y, &st.x, &pending, &st.anchor_row,
                          &st.anchor_col, &last, &glyph, &sequence, &scrolled, &st.top, &st.bottom))
        goto done;
    st.pending = (uint32_t)pending;
    st.last = last;
    st.glyph = glyph;
    st.sequence = sequence;
    st.scrolled = scrolled;
    st.pen = (uint32_t)pen_id;
    for (uint32_t y = 0; y < n; y++)
        if (aux[y] != NULL)
            Py_INCREF((PyObject *)aux[y]); /* the engine owns one reference per row */
    engaged = 1;
    const int status = vtp_load(self->engine, &st, rows, wrapped, identity, aux,
                                (const uint32_t *const *)remap, remap_len,
                                (const vtp_ext_cell *const *)exts, ext_counts, charges, tabs.buf,
                                options, meta, &limits);
    if (status != VTP_OK) {
        /* vtp_load may already own some rows; only release what it did not take. */
        if (status == VTP_ERR_ROW || status == VTP_ERR_ARGUMENT || status == VTP_ERR_STYLE) { /* vtp_load took nothing */
            for (uint32_t y = 0; y < n; y++)
                if (aux[y] != NULL)
                    Py_DECREF((PyObject *)aux[y]);
        }
        if (status == VTP_ERR_ROW)
            PyErr_SetString(PyExc_ValueError, "row");
        else if (status == VTP_ERR_STYLE)
            PyErr_SetString(PyExc_ValueError, "style table is full");
        else
            PyErr_Format(PyExc_ValueError, "load failed (%d)", status);
        goto done;
    }
    self->drained = vtp_serial(self->engine);
    self->busy = self->claimed = 0;
    Py_INCREF(Py_None);
    result = Py_None;
done:
    (void)engaged;
    for (uint32_t y = 0; y < held; y++)
        PyBuffer_Release(&views[y]);
    if (remap != NULL)
        for (uint32_t y = 0; y < n; y++)
            PyMem_Free(remap[y]);
    if (exts != NULL)
        for (uint32_t y = 0; y < n; y++)
            PyMem_Free(exts[y]);
    PyMem_Free(exts);
    PyMem_Free(ext_counts);
    PyMem_Free(charges);
    ENGINE_UNLOCK(self);
    PyBuffer_Release(&tabs);
    PyMem_Free(rows);
    PyMem_Free(wrapped);
    PyMem_Free(identity);
    PyMem_Free(aux);
    PyMem_Free(views);
    PyMem_Free(remap);
    PyMem_Free(remap_len);
    return result;
}

/* Apply a prefix; return the number of bytes left unconsumed (zero when all were applied). */
static PyObject *feed_with(EngineObject *self, PyObject *data, int seal) {
    if (!need_engine(self))
        return NULL;
    Py_buffer view;
    const uint8_t *buf;
    Py_ssize_t length;
    int held = 0;
    if (PyBytes_CheckExact(data)) {
        buf = (const uint8_t *)PyBytes_AS_STRING(data);
        length = PyBytes_GET_SIZE(data);
    } else {
        if (PyObject_GetBuffer(data, &view, PyBUF_SIMPLE) < 0)
            return NULL;
        held = 1;
        buf = (const uint8_t *)view.buf;
        length = view.len;
    }
    ENGINE_LOCK(self);
    if (self->claimed) {
        ENGINE_UNLOCK(self);
        if (held)
            PyBuffer_Release(&view);
        return PyLong_FromLongLong(ENGINE_CLAIMED);
    }
    /* The call runs under the engine mutex (the GIL before 3.13), so a claim cannot land inside
     * it. A read that ends inside this call frees the gate; any other keeps it. */
    const size_t used = vtp_feed(self->engine, buf, (size_t)length, seal);
    const int failed = vtp_failed(self->engine);
    const int token = vtp_last_stop(self->engine) == VTP_STOP_TOKEN;
    if (!(seal && !token && used == (size_t)length)) {
        self->busy = 1;
        self->owner = PyThread_get_thread_ident();
    } else if (self->busy) {
        self->busy = 0; /* the last call of a read that spanned several */
    }
    ENGINE_UNLOCK(self);
    if (held)
        PyBuffer_Release(&view);
    if (failed) {
        PyErr_NoMemory();
        return NULL;
    }
    /* The bytes left, or their bitwise complement when the call stopped at a finished OSC token. */
    const Py_ssize_t left = length - (Py_ssize_t)used;
    return PyLong_FromSsize_t(token ? ~left : left);
}

/* feed seals a fully consumed read; apply leaves sealing to the caller's own read boundary. */
static PyObject *engine_feed(EngineObject *self, PyObject *data) { return feed_with(self, data, 1); }
static PyObject *engine_apply(EngineObject *self, PyObject *data) { return feed_with(self, data, 0); }

static PyObject *engine_seal(EngineObject *self, PyObject *Py_UNUSED(ignored)) {
    if (!need_engine(self))
        return NULL;
    ENGINE_LOCK(self);
    const int sealed = vtp_seal(self->engine);
    self->busy = 0; /* a seal ends the read */
    ENGINE_UNLOCK(self);
    return PyBool_FromLong(sealed);
}

/* Seal now even when nothing changed: the commit of a synchronized update. */
static PyObject *engine_seal_force(EngineObject *self, PyObject *Py_UNUSED(ignored)) {
    if (!need_engine(self))
        return NULL;
    ENGINE_LOCK(self);
    const int sealed = vtp_seal_force(self->engine);
    self->busy = 0;
    ENGINE_UNLOCK(self);
    return PyBool_FromLong(sealed);
}

/* Hold or release publication (synchronized output). */
static PyObject *engine_hold(EngineObject *self, PyObject *arg) {
    if (!need_engine(self))
        return NULL;
    const int hold = PyObject_IsTrue(arg);
    if (hold < 0)
        return NULL;
    ENGINE_LOCK(self);
    vtp_hold_set(self->engine, hold);
    ENGINE_UNLOCK(self);
    Py_RETURN_NONE;
}

/* The private modes the engine hands to the host as tokens: a bitmap and whether 2026 is included. */
static PyObject *engine_modes(EngineObject *self, PyObject *args) {
    Py_buffer bits;
    int own_sync;
    if (!need_engine(self) || !PyArg_ParseTuple(args, "y*p", &bits, &own_sync))
        return NULL;
    ENGINE_LOCK(self);
    vtp_modes_set(self->engine, (const uint8_t *)bits.buf, (size_t)bits.len, own_sync);
    ENGINE_UNLOCK(self);
    PyBuffer_Release(&bits);
    Py_RETURN_NONE;
}

/* The read is over without a seal (the host adopted the engine's state): free the gate. */
static PyObject *engine_leave(EngineObject *self, PyObject *Py_UNUSED(ignored)) {
    ENGINE_LOCK(self);
    self->busy = 0;
    ENGINE_UNLOCK(self);
    Py_RETURN_NONE;
}

/* Claim the engine for a restore: wait, at most `timeout` seconds, for a read another thread has
 * in flight, then make every later feed return ENGINE_CLAIMED. The thread that owns the read
 * (a restore from inside its own feed) never waits for itself. */
/* Seconds on a monotonic clock: the claim's bound is a real deadline, not a count of sleeps. */
static double monotonic_seconds(void) {
#ifdef _WIN32
    return (double)GetTickCount64() / 1000.0;
#else
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec + (double)ts.tv_nsec / 1e9;
#endif
}

static PyObject *engine_claim(EngineObject *self, PyObject *args) {
    double timeout = 5.0;
    if (!PyArg_ParseTuple(args, "|d", &timeout))
        return NULL;
    const unsigned long me = PyThread_get_thread_ident();
    const double deadline = monotonic_seconds() + timeout;
    for (;;) {
        ENGINE_LOCK(self);
        if (!self->busy || self->owner == me) {
            self->claimed = 1;
            ENGINE_UNLOCK(self);
            Py_RETURN_NONE;
        }
        ENGINE_UNLOCK(self);
        if (monotonic_seconds() >= deadline) {
            PyErr_SetString(PyExc_RuntimeError, "restore timed out waiting for a read on another thread");
            return NULL;
        }
        Py_BEGIN_ALLOW_THREADS
#ifdef _WIN32
        Sleep(1);
#else
        usleep(50);
#endif
        Py_END_ALLOW_THREADS
    }
}

static PyObject *engine_drain(EngineObject *self, PyObject *Py_UNUSED(ignored)) {
    if (!need_engine(self))
        return NULL;
    ENGINE_LOCK(self);
    const uint64_t serial = vtp_serial(self->engine);
    const uint64_t fresh = serial - self->drained;
    uint64_t ledger[VTP_LEDGER];
    const size_t count = fresh < VTP_LEDGER ? (size_t)fresh : VTP_LEDGER;
    const size_t got = vtp_ledger(self->engine, ledger, VTP_LEDGER);
    vtp_snap *snap = vtp_latest(self->engine);
    self->drained = serial;
    ENGINE_UNLOCK(self);
    /* The ledger returns the newest entries; keep only those published since the last drain. */
    PyObject *charges = PyTuple_New((Py_ssize_t)count);
    if (charges == NULL) {
        if (snap != NULL)
            vtp_snap_release(snap);
        return NULL;
    }
    for (size_t i = 0; i < count; i++) {
        PyObject *value = PyLong_FromUnsignedLongLong(ledger[got - count + i]);
        if (value == NULL) {
            Py_DECREF(charges);
            if (snap != NULL)
                vtp_snap_release(snap);
            return NULL;
        }
        PyTuple_SET_ITEM(charges, (Py_ssize_t)i, value);
    }
    return Py_BuildValue("(KNN)", (unsigned long long)fresh, charges, wrap_snapshot(snap, self->cols));
}

static PyObject *engine_latest(EngineObject *self, PyObject *Py_UNUSED(ignored)) {
    if (!need_engine(self))
        return NULL;
    ENGINE_LOCK(self);
    vtp_snap *snap = vtp_latest(self->engine);
    ENGINE_UNLOCK(self);
    return wrap_snapshot(snap, self->cols);
}

static PyObject *engine_state(EngineObject *self, PyObject *Py_UNUSED(ignored)) {
    if (!need_engine(self))
        return NULL;
    vtp_state st;
    ENGINE_LOCK(self);
    vtp_state_get(self->engine, &st);
    ENGINE_UNLOCK(self);
    return Py_BuildValue("(IIOIIiKKKLIIII)", st.y, st.x, st.pending ? Py_True : Py_False,
                         st.anchor_row, st.anchor_col, st.last, (unsigned long long)st.glyph,
                         (unsigned long long)st.sequence, (unsigned long long)st.scrolled,
                         (long long)st.last_start, st.touched, st.top, st.bottom, st.options);
}

static PyObject *engine_pen(EngineObject *self, PyObject *Py_UNUSED(ignored)) {
    if (!need_engine(self))
        return NULL;
    vtp_state st;
    vtp_style s;
    ENGINE_LOCK(self);
    vtp_state_get(self->engine, &st);
    vtp_style_get(vtp_engine_styles(self->engine), st.pen, &s);
    ENGINE_UNLOCK(self);
    return Py_BuildValue("(IIII)", s.fg, s.bg, s.underline_color, s.attrs);
}

/* saved_load(valid, y, x, pending, wrap, key[, link]): the host's saved cursor, when the engine can
 * restore it, and the Hyperlink it saved with it. */
static PyObject *engine_saved_load(EngineObject *self, PyObject *args) {
    int valid, pending, wrap, protect = 0, origin = 0;
    unsigned int y, x;
    PyObject *key, *link = Py_None;
    if (!PyArg_ParseTuple(args, "pIIppO|Opp", &valid, &y, &x, &pending, &wrap, &key, &link, &protect,
                          &origin))
        return NULL;
    if (!need_engine(self))
        return NULL;
    vtp_style s = {0};
    if (valid && !PyArg_ParseTuple(key, "IIII", &s.fg, &s.bg, &s.underline_color, &s.attrs))
        return NULL;
    vtp_link_desc desc = {0};
    if (valid && link != Py_None && link_desc(link, &desc) < 0)
        return NULL;
    ENGINE_LOCK(self);
    vtp_saved_load(self->engine, valid, y, x, pending, wrap, &s,
                   valid && link != Py_None ? &desc : NULL, protect, origin);
    ENGINE_UNLOCK(self);
    Py_RETURN_NONE;
}

/* set_link(link): the current Hyperlink, or None. */
static PyObject *engine_set_link(EngineObject *self, PyObject *args) {
    PyObject *link;
    if (!PyArg_ParseTuple(args, "O", &link) || !need_engine(self))
        return NULL;
    vtp_link_desc desc = {0};
    if (link != Py_None && link_desc(link, &desc) < 0)
        return NULL;
    ENGINE_LOCK(self);
    const int status = vtp_link_set(self->engine, link != Py_None ? &desc : NULL);
    ENGINE_UNLOCK(self);
    if (status < 0)
        return PyErr_NoMemory();
    Py_RETURN_NONE;
}

/* link(): the current Hyperlink object, or None. */
static PyObject *engine_link(EngineObject *self, PyObject *Py_UNUSED(ignored)) {
    if (!need_engine(self))
        return NULL;
    ENGINE_LOCK(self);
    PyObject *link = (PyObject *)vtp_link_get(self->engine);
    Py_XINCREF(link);
    ENGINE_UNLOCK(self);
    return link != NULL ? link : Py_NewRef(Py_None);
}

/* saved(): (y, x, pending, wrap, key, touched_first, link) when the engine saved the cursor itself since load, else None. */
static PyObject *engine_saved(EngineObject *self, PyObject *Py_UNUSED(ignored)) {
    if (!need_engine(self))
        return NULL;
    uint32_t y, x, pending;
    int wrap, touched_first, protect = 0, origin = 0;
    vtp_style s;
    void *link = NULL;
    ENGINE_LOCK(self);
    const int native = vtp_saved_get(self->engine, &y, &x, &pending, &wrap, &s, &touched_first, &link,
                                     &protect, &origin);
    Py_XINCREF((PyObject *)link);
    ENGINE_UNLOCK(self);
    if (!native)
        Py_RETURN_NONE;
    PyObject *result = Py_BuildValue("(IIOO(IIII)iOOO)", y, x, pending ? Py_True : Py_False,
                                     wrap ? Py_True : Py_False, s.fg, s.bg, s.underline_color,
                                     s.attrs, touched_first,
                                     link != NULL ? (PyObject *)link : Py_None,
                                     protect ? Py_True : Py_False, origin ? Py_True : Py_False);
    Py_XDECREF((PyObject *)link);
    return result;
}

static PyObject *engine_rows(EngineObject *self, PyObject *Py_UNUSED(ignored)) {
    if (!need_engine(self))
        return NULL;
    PyObject *out = PyTuple_New(self->rows);
    if (out == NULL)
        return NULL;
    ENGINE_LOCK(self);
    vtp_styles *table = vtp_engine_styles(self->engine);
    for (uint32_t y = 0; y < self->rows; y++) {
        PyObject *item = handle_row(vtp_view_row(self->engine, y), table, self->cols, 0);
        if (item == NULL) {
            ENGINE_UNLOCK(self);
            Py_DECREF(out);
            return NULL;
        }
        PyTuple_SET_ITEM(out, y, item);
    }
    ENGINE_UNLOCK(self);
    return out;
}

static PyObject *engine_token(EngineObject *self, PyObject *Py_UNUSED(ignored)) {
    if (!need_engine(self))
        return NULL;
    uint32_t code, terminator;
    const uint8_t *data;
    size_t length;
    ENGINE_LOCK(self);
    const int have = vtp_token(self->engine, &code, &data, &length, &terminator);
    PyObject *payload = have ? PyBytes_FromStringAndSize((const char *)data, (Py_ssize_t)length) : NULL;
    ENGINE_UNLOCK(self);
    if (!have)
        Py_RETURN_NONE;
    if (payload == NULL)
        return NULL;
    return Py_BuildValue("(INI)", code, payload, terminator);
}

static PyObject *engine_pending(EngineObject *self, PyObject *Py_UNUSED(ignored)) {
    if (!need_engine(self))
        return NULL;
    ENGINE_LOCK(self);
    const size_t length = vtp_pending_length(self->engine);
    PyObject *out = PyBytes_FromStringAndSize(NULL, (Py_ssize_t)length);
    if (out != NULL && length)
        vtp_pending_take(self->engine, (uint8_t *)PyBytes_AS_STRING(out), length);
    ENGINE_UNLOCK(self);
    return out;
}

static PyObject *engine_pending_length(EngineObject *self, void *closure) {
    (void)closure;
    if (!need_engine(self))
        return NULL;
    ENGINE_LOCK(self);
    const size_t length = vtp_pending_length(self->engine);
    ENGINE_UNLOCK(self);
    return PyLong_FromSize_t(length);
}

static PyObject *engine_set_meta(EngineObject *self, PyObject *args) {
    unsigned long long meta;
    int dirty = 1;
    if (!need_engine(self) || !PyArg_ParseTuple(args, "K|p", &meta, &dirty))
        return NULL;
    ENGINE_LOCK(self);
    vtp_set_meta(self->engine, meta);
    if (!dirty)
        vtp_meta_clean(self->engine);
    ENGINE_UNLOCK(self);
    Py_RETURN_NONE;
}

static const char *stop_names[VTP_STOP_COUNT] = {
    "done",       "esc",        "control",   "high",         "del",      "csi_final",
    "csi_shape",  "csi_long",   "osc_host",  "dcs_host",     "apc_host", "string_esc",
    "string_limit", "last_opaque", "style_full", "erase_mode", "token", "unicode",
};

static int put_u64(PyObject *dict, const char *name, uint64_t value) {
    PyObject *v = PyLong_FromUnsignedLongLong(value);
    if (v == NULL)
        return -1;
    const int status = PyDict_SetItemString(dict, name, v);
    Py_DECREF(v);
    return status;
}

static PyObject *counters_dict(const vtp_counters *c) {
    PyObject *out = PyDict_New();
    PyObject *stops = PyDict_New();
    PyObject *finals = PyDict_New();
    if (out == NULL || stops == NULL || finals == NULL)
        goto fail;
    for (int i = 1; i < VTP_STOP_COUNT; i++)
        if (put_u64(stops, stop_names[i], c->stops[i]) < 0)
            goto fail;
    for (int i = 0; i < 128; i++) {
        if (c->csi_finals[i] == 0)
            continue;
        const char key[2] = {(char)i, 0};
        if (put_u64(finals, key, c->csi_finals[i]) < 0)
            goto fail;
    }
    const struct {
        const char *name;
        uint64_t value;
    } fields[] = {
        {"native_calls", c->native_calls},     {"bytes_applied", c->bytes_applied},
        {"bytes_handed_back", c->bytes_handed_back}, {"publications", c->publications},
        {"snapshots", c->snapshots},           {"rows_sealed", c->rows_sealed},
        {"rows_copied", c->rows_copied},       {"bytes_copied", c->bytes_copied},
        {"allocations", c->allocations},       {"live_bytes", c->live_bytes},
        {"peak_live_bytes", c->peak_live_bytes}, {"scrolls", c->scrolls},
        {"csi_applied", c->csi_applied},       {"sgr_applied", c->sgr_applied},
        {"cursor_applied", c->cursor_applied}, {"erase_applied", c->erase_applied},
        {"rep_applied", c->rep_applied},       {"rep_cells", c->rep_cells},
        {"strings_skipped", c->strings_skipped}, {"string_bytes", c->string_bytes},
        {"tokens", c->tokens},                 {"continuations", c->continuations},
        {"pending_reclaimed", c->pending_reclaimed}, {"styles_interned", c->styles_interned},
        {"hist_pushed", c->hist_pushed},       {"hist_evicted", c->hist_evicted},
        {"hist_replaced", c->hist_replaced},   {"hist_views", c->hist_views},
        {"hist_recycled", c->hist_recycled},   {"hist_loaded", c->hist_loaded},
        {"styles_rolled", c->styles_rolled},
        {"hist_compacted", c->hist_compacted}, {"hist_compact_saved", c->hist_compact_saved},
        {"scalars", c->scalars},               {"scalars_wide", c->scalars_wide},
        {"joins", c->joins},                   {"spacers", c->spacers},
        {"utf8_pending", c->utf8_pending},
        {"links", c->links},                   {"links_live", c->links_live},
    };
    for (size_t i = 0; i < sizeof fields / sizeof fields[0]; i++)
        if (put_u64(out, fields[i].name, fields[i].value) < 0)
            goto fail;
    if (PyDict_SetItemString(out, "stops", stops) < 0 ||
        PyDict_SetItemString(out, "csi_finals", finals) < 0)
        goto fail;
    Py_DECREF(stops);
    Py_DECREF(finals);
    return out;
fail:
    Py_XDECREF(out);
    Py_XDECREF(stops);
    Py_XDECREF(finals);
    return NULL;
}

static PyObject *engine_counters(EngineObject *self, PyObject *Py_UNUSED(ignored)) {
    if (!need_engine(self))
        return NULL;
    vtp_counters c;
    ENGINE_LOCK(self);
    vtp_counters_get(self->engine, &c);
    ENGINE_UNLOCK(self);
    return counters_dict(&c);
}

static PyObject *engine_get_stop(EngineObject *self, void *closure) {
    if (!need_engine(self))
        return NULL;
    (void)closure;
    ENGINE_LOCK(self);
    const unsigned long stop = vtp_last_stop(self->engine);
    ENGINE_UNLOCK(self);
    return PyLong_FromUnsignedLong(stop);
}

static PyObject *engine_get_serial(EngineObject *self, void *closure) {
    if (!need_engine(self))
        return NULL;
    (void)closure;
    ENGINE_LOCK(self);
    const unsigned long long serial = vtp_serial(self->engine);
    ENGINE_UNLOCK(self);
    return PyLong_FromUnsignedLongLong(serial);
}

static PyObject *engine_get_digest(EngineObject *self, void *closure) {
    if (!need_engine(self))
        return NULL;
    (void)closure;
    ENGINE_LOCK(self);
    const unsigned long long digest = vtp_digest(self->engine);
    ENGINE_UNLOCK(self);
    return PyLong_FromUnsignedLongLong(digest);
}

static PyObject *engine_get_address(EngineObject *self, void *closure) {
    if (!need_engine(self))
        return NULL;
    (void)closure;
    return PyLong_FromVoidPtr(self->engine);
}

/* load_history(rows, wrapped, identity, aux, palettes, charges): install the host's archive. */
/* baseline(ys, rows, wrapped, identities, palettes, charges, exts, (y, x, pending, scrolled), hist_same, meta_differs):
 * make the host's last publication the picture later seals compare against. */
static PyObject *engine_baseline(EngineObject *self, PyObject *args) {
    PyObject *y_list, *row_list, *wrapped_list, *identity_list, *palette_list;
    PyObject *charge_list, *ext_list, *state_tuple;
    int hist_same, meta_differs;
    if (!PyArg_ParseTuple(args, "OOOOOOOOpp", &y_list, &row_list, &wrapped_list, &identity_list,
                          &palette_list, &charge_list, &ext_list, &state_tuple, &hist_same,
                          &meta_differs))
        return NULL;
    if (!need_engine(self))
        return NULL;
    const Py_ssize_t n = PyList_Size(y_list);
    if (n < 0 || PyList_Size(row_list) != n || PyList_Size(wrapped_list) != n ||
        PyList_Size(identity_list) != n || PyList_Size(palette_list) != n || PyList_Size(charge_list) != n ||
        PyList_Size(ext_list) != n) {
        if (!PyErr_Occurred())
            PyErr_SetString(PyExc_ValueError, "baseline needs one entry per changed row");
        return NULL;
    }
    vtp_state published = {0};
    int pending;
    unsigned long long scrolled;
    if (!PyArg_ParseTuple(state_tuple, "IIpK", &published.y, &published.x, &pending, &scrolled))
        return NULL;
    published.pending = (uint32_t)pending;
    published.scrolled = scrolled;
    PyObject *result = NULL;
    uint32_t *ys = PyMem_Calloc((size_t)n + 1, sizeof *ys);
    const uint8_t **rows = PyMem_Calloc((size_t)n + 1, sizeof *rows);
    uint8_t *wrapped = PyMem_Calloc((size_t)n + 1, 1);
    uint64_t *identity = PyMem_Calloc((size_t)n + 1, sizeof *identity);
    Py_buffer *views = PyMem_Calloc((size_t)n + 1, sizeof *views);
    uint32_t **remap = PyMem_Calloc((size_t)n + 1, sizeof *remap);
    uint32_t *remap_len = PyMem_Calloc((size_t)n + 1, sizeof *remap_len);
    uint32_t *charge = PyMem_Calloc((size_t)n + 1, sizeof *charge);
    vtp_ext_cell **exts = PyMem_Calloc((size_t)n + 1, sizeof *exts);
    uint32_t *ext_counts = PyMem_Calloc((size_t)n + 1, sizeof *ext_counts);
    Py_ssize_t held = 0;
    if (!ys || !rows || !wrapped || !identity || !views || !remap || !remap_len || !charge || !exts ||
        !ext_counts) {
        PyErr_NoMemory();
        goto done;
    }
    ENGINE_LOCK(self);
    for (Py_ssize_t i = 0; i < n; i++) {
        const unsigned long y = PyLong_AsUnsignedLong(PyList_GET_ITEM(y_list, i));
        if (y == (unsigned long)-1 && PyErr_Occurred())
            goto unlock;
        ys[i] = (uint32_t)y;
        if (PyObject_GetBuffer(PyList_GET_ITEM(row_list, i), &views[i], PyBUF_SIMPLE) < 0)
            goto unlock;
        held++;
        if (views[i].len != (Py_ssize_t)self->cols * VTP_COLUMN) {
            PyErr_SetString(PyExc_ValueError, "row has the wrong byte length");
            goto unlock;
        }
        rows[i] = views[i].buf;
        wrapped[i] = (uint8_t)PyObject_IsTrue(PyList_GET_ITEM(wrapped_list, i));
        identity[i] = PyLong_AsUnsignedLongLong(PyList_GET_ITEM(identity_list, i));
        if (identity[i] == (uint64_t)-1 && PyErr_Occurred())
            goto unlock;
        const unsigned long c = PyLong_AsUnsignedLong(PyList_GET_ITEM(charge_list, i));
        if (c == (unsigned long)-1 && PyErr_Occurred())
            goto unlock;
        charge[i] = (uint32_t)c;
        if (parse_ext_row(self, PyList_GET_ITEM(ext_list, i), &exts[i], &ext_counts[i]) < 0)
            goto unlock;
        PyObject *palette = PyList_GET_ITEM(palette_list, i);
        if (palette != Py_None) {
            const Py_ssize_t count = PyTuple_Size(palette);
            if (count < 0)
                goto unlock;
            remap[i] = PyMem_Calloc((size_t)count + 1, sizeof(uint32_t));
            if (remap[i] == NULL) {
                PyErr_NoMemory();
                goto unlock;
            }
            remap_len[i] = (uint32_t)count;
            for (Py_ssize_t k = 0; k < count; k++) {
                int32_t id;
                if (intern_key(self, PyTuple_GET_ITEM(palette, k), &id) < 0)
                    goto unlock;
                remap[i][k] = (uint32_t)id;
            }
        }
    }
    {
        const int status = vtp_baseline(self->engine, (uint32_t)n, ys, rows, wrapped, identity,
                                        (const uint32_t *const *)remap, remap_len,
                                        (const vtp_ext_cell *const *)exts, ext_counts, charge,
                                        &published, hist_same, meta_differs);
        if (status == VTP_ERR_ROW)
            PyErr_SetString(PyExc_ValueError, "row");
        else if (status == VTP_ERR_STYLE)
            PyErr_SetString(PyExc_ValueError, "style table is full");
        else if (status != VTP_OK)
            PyErr_Format(PyExc_ValueError, "baseline failed (%d)", status);
        else {
            Py_INCREF(Py_None);
            result = Py_None;
        }
    }
unlock:
    ENGINE_UNLOCK(self);
done:
    for (Py_ssize_t i = 0; i < held; i++)
        PyBuffer_Release(&views[i]);
    if (remap != NULL)
        for (Py_ssize_t i = 0; i < n; i++)
            PyMem_Free(remap[i]);
    if (exts != NULL)
        for (Py_ssize_t i = 0; i < n; i++)
            PyMem_Free(exts[i]);
    PyMem_Free(ys);
    PyMem_Free(rows);
    PyMem_Free(wrapped);
    PyMem_Free(identity);
    PyMem_Free(views);
    PyMem_Free(remap);
    PyMem_Free(remap_len);
    PyMem_Free(charge);
    PyMem_Free(exts);
    PyMem_Free(ext_counts);
    return result;
}

static PyObject *engine_load_history(EngineObject *self, PyObject *args) {
    PyObject *row_list, *wrapped_list, *identity_list, *aux_list, *palette_list, *charge_list;
    PyObject *ext_list;
    if (!PyArg_ParseTuple(args, "OOOOOOO", &row_list, &wrapped_list, &identity_list, &aux_list,
                          &palette_list, &charge_list, &ext_list))
        return NULL;
    if (!need_engine(self))
        return NULL;
    const Py_ssize_t n = PyList_Size(row_list);
    if (n < 0 || PyList_Size(wrapped_list) != n || PyList_Size(identity_list) != n ||
        PyList_Size(aux_list) != n || PyList_Size(palette_list) != n ||
        PyList_Size(charge_list) != n || PyList_Size(ext_list) != n) {
        if (!PyErr_Occurred())
            PyErr_SetString(PyExc_ValueError, "load_history needs one entry per row");
        return NULL;
    }
    PyObject *result = NULL;
    const uint8_t **rows = PyMem_Calloc((size_t)n + 1, sizeof *rows);
    uint8_t *wrapped = PyMem_Calloc((size_t)n + 1, 1);
    uint64_t *identity = PyMem_Calloc((size_t)n + 1, sizeof *identity);
    void **aux = PyMem_Calloc((size_t)n + 1, sizeof *aux);
    Py_buffer *views = PyMem_Calloc((size_t)n + 1, sizeof *views);
    uint32_t **remap = PyMem_Calloc((size_t)n + 1, sizeof *remap);
    uint32_t *remap_len = PyMem_Calloc((size_t)n + 1, sizeof *remap_len);
    uint32_t *charge = PyMem_Calloc((size_t)n + 1, sizeof *charge);
    vtp_ext_cell **exts = PyMem_Calloc((size_t)n + 1, sizeof *exts);
    uint32_t *ext_counts = PyMem_Calloc((size_t)n + 1, sizeof *ext_counts);
    Py_ssize_t held = 0;
    if (!rows || !wrapped || !identity || !aux || !views || !remap || !remap_len || !charge ||
        !exts || !ext_counts) {
        PyErr_NoMemory();
        goto done;
    }
    ENGINE_LOCK(self);
    for (Py_ssize_t y = 0; y < n; y++) {
        if (PyObject_GetBuffer(PyList_GET_ITEM(row_list, y), &views[y], PyBUF_SIMPLE) < 0)
            goto unlock;
        held++;
        if (views[y].len != (Py_ssize_t)self->cols * VTP_COLUMN) {
            PyErr_SetString(PyExc_ValueError, "row has the wrong byte length");
            goto unlock;
        }
        rows[y] = views[y].buf;
        wrapped[y] = (uint8_t)PyObject_IsTrue(PyList_GET_ITEM(wrapped_list, y));
        identity[y] = PyLong_AsUnsignedLongLong(PyList_GET_ITEM(identity_list, y));
        if (identity[y] == (uint64_t)-1 && PyErr_Occurred())
            goto unlock;
        PyObject *item = PyList_GET_ITEM(aux_list, y);
        aux[y] = item == Py_None ? NULL : item;
        const unsigned long c = PyLong_AsUnsignedLong(PyList_GET_ITEM(charge_list, y));
        if (c == (unsigned long)-1 && PyErr_Occurred())
            goto unlock;
        charge[y] = (uint32_t)c;
        if (parse_ext_row(self, PyList_GET_ITEM(ext_list, y), &exts[y], &ext_counts[y]) < 0)
            goto unlock;
        PyObject *palette = PyList_GET_ITEM(palette_list, y);
        if (palette != Py_None) {
            const Py_ssize_t count = PyTuple_Size(palette);
            if (count < 0)
                goto unlock;
            remap[y] = PyMem_Calloc((size_t)count + 1, sizeof(uint32_t));
            if (remap[y] == NULL) {
                PyErr_NoMemory();
                goto unlock;
            }
            remap_len[y] = (uint32_t)count;
            for (Py_ssize_t k = 0; k < count; k++) {
                int32_t id;
                if (intern_key(self, PyTuple_GET_ITEM(palette, k), &id) < 0)
                    goto unlock;
                remap[y][k] = (uint32_t)id;
            }
        }
    }
    for (Py_ssize_t y = 0; y < n; y++)
        if (aux[y] != NULL)
            Py_INCREF((PyObject *)aux[y]);
    const int status = vtp_hist_load(self->engine, (uint32_t)n, rows, wrapped, identity, aux,
                                     (const uint32_t *const *)remap, remap_len,
                                     (const vtp_ext_cell *const *)exts, ext_counts, charge);
    if (status != VTP_OK) {
        if (status == VTP_ERR_ROW || status == VTP_ERR_ARGUMENT || status == VTP_ERR_STYLE)
            for (Py_ssize_t y = 0; y < n; y++)
                if (aux[y] != NULL)
                    Py_DECREF((PyObject *)aux[y]);
        if (status == VTP_ERR_ROW)
            PyErr_SetString(PyExc_ValueError, "row");
        else if (status == VTP_ERR_STYLE)
            PyErr_SetString(PyExc_ValueError, "style table is full");
        else
            PyErr_Format(PyExc_ValueError, "load_history failed (%d)", status);
        goto unlock;
    }
    Py_INCREF(Py_None);
    result = Py_None;
unlock:
    ENGINE_UNLOCK(self);
done:
    for (Py_ssize_t y = 0; y < held; y++)
        PyBuffer_Release(&views[y]);
    if (remap != NULL)
        for (Py_ssize_t y = 0; y < n; y++)
            PyMem_Free(remap[y]);
    PyMem_Free(rows);
    PyMem_Free(wrapped);
    PyMem_Free(identity);
    PyMem_Free(aux);
    PyMem_Free(views);
    PyMem_Free(remap);
    PyMem_Free(remap_len);
    PyMem_Free(charge);
    if (exts != NULL)
        for (Py_ssize_t y = 0; y < n; y++)
            PyMem_Free(exts[y]);
    PyMem_Free(exts);
    PyMem_Free(ext_counts);
    return result;
}

static PyObject *engine_pending_set(EngineObject *self, PyObject *value) {
    if (!need_engine(self))
        return NULL;
    Py_buffer view;
    if (PyObject_GetBuffer(value, &view, PyBUF_SIMPLE) < 0)
        return NULL;
    ENGINE_LOCK(self);
    const int status = vtp_pending_set(self->engine, view.buf, (size_t)view.len);
    ENGINE_UNLOCK(self);
    PyBuffer_Release(&view);
    if (status != 0) {
        PyErr_SetString(PyExc_ValueError, "pending bytes are not an unfinished UTF-8 scalar");
        return NULL;
    }
    Py_RETURN_NONE;
}

static PyObject *engine_leading_set(EngineObject *self, PyObject *value) {
    if (!need_engine(self))
        return NULL;
    Py_buffer view;
    if (PyObject_GetBuffer(value, &view, PyBUF_SIMPLE) < 0)
        return NULL;
    ENGINE_LOCK(self);
    const int status = vtp_leading_set(self->engine, view.buf, (size_t)view.len);
    ENGINE_UNLOCK(self);
    PyBuffer_Release(&view);
    if (status != 0) {
        PyErr_SetString(PyExc_ValueError, "the held prepend is too long");
        return NULL;
    }
    Py_RETURN_NONE;
}

static PyObject *engine_leading(EngineObject *self, PyObject *Py_UNUSED(ignored)) {
    if (!need_engine(self))
        return NULL;
    const uint8_t *text;
    ENGINE_LOCK(self);
    const size_t len = vtp_leading_get(self->engine, &text);
    PyObject *out = PyBytes_FromStringAndSize((const char *)text, (Py_ssize_t)len);
    ENGINE_UNLOCK(self);
    return out;
}

static PyObject *engine_last_text(EngineObject *self, PyObject *Py_UNUSED(ignored)) {
    if (!need_engine(self))
        return NULL;
    const uint8_t *text;
    ENGINE_LOCK(self);
    const size_t len = vtp_last_text(self->engine, &text);
    PyObject *out = PyBytes_FromStringAndSize((const char *)text, (Py_ssize_t)len);
    ENGINE_UNLOCK(self);
    return out;
}

static PyObject *engine_hist_info(EngineObject *self, PyObject *Py_UNUSED(ignored)) {
    if (!need_engine(self))
        return NULL;
    uint64_t count, bytes, gen;
    ENGINE_LOCK(self);
    vtp_hist_info(self->engine, &count, &bytes, &gen);
    ENGINE_UNLOCK(self);
    return Py_BuildValue("(KKK)", (unsigned long long)count, (unsigned long long)bytes,
                         (unsigned long long)gen);
}

static PyObject *engine_hist_clear(EngineObject *self, PyObject *Py_UNUSED(ignored)) {
    if (!need_engine(self))
        return NULL;
    ENGINE_LOCK(self);
    vtp_hist_clear(self->engine);
    ENGINE_UNLOCK(self);
    Py_RETURN_NONE;
}

/* A retained, immutable view of the archive as it stands, or None when it is empty. */
static PyObject *engine_hist_view(EngineObject *self, PyObject *Py_UNUSED(ignored)) {
    if (!need_engine(self))
        return NULL;
    ENGINE_LOCK(self);
    vtp_hview *view = vtp_hist_view(self->engine);
    const int failed = vtp_failed(self->engine);
    ENGINE_UNLOCK(self);
    if (view == NULL) {
        if (failed)
            return PyErr_NoMemory();
        Py_RETURN_NONE;
    }
    HistObject *obj = PyObject_New(HistObject, &HistType);
    if (obj == NULL) {
        vtp_hview_release(view);
        return NULL;
    }
    obj->view = view; /* consumes the retained reference */
    obj->cols = self->cols;
    return (PyObject *)obj;
}

static PyMethodDef engine_methods[] = {
    {"load_history", (PyCFunction)engine_load_history, METH_VARARGS, NULL},
    {"baseline", (PyCFunction)engine_baseline, METH_VARARGS, NULL},
    {"hist_info", (PyCFunction)engine_hist_info, METH_NOARGS, NULL},
    {"last_text", (PyCFunction)engine_last_text, METH_NOARGS, NULL},
    {"pending_set", (PyCFunction)engine_pending_set, METH_O, NULL},
    {"leading_set", (PyCFunction)engine_leading_set, METH_O, NULL},
    {"leading", (PyCFunction)engine_leading, METH_NOARGS, NULL},
    {"hist_clear", (PyCFunction)engine_hist_clear, METH_NOARGS, NULL},
    {"hist_view", (PyCFunction)engine_hist_view, METH_NOARGS, NULL},
    {"load", (PyCFunction)engine_load, METH_VARARGS, NULL},
    {"feed", (PyCFunction)engine_feed, METH_O, NULL},
    {"apply", (PyCFunction)engine_apply, METH_O, NULL},
    {"seal", (PyCFunction)engine_seal, METH_NOARGS, NULL},
    {"leave", (PyCFunction)engine_leave, METH_NOARGS, NULL},
    {"seal_force", (PyCFunction)engine_seal_force, METH_NOARGS, NULL},
    {"hold", (PyCFunction)engine_hold, METH_O, NULL},
    {"modes", (PyCFunction)engine_modes, METH_VARARGS, NULL},
    {"claim", (PyCFunction)engine_claim, METH_VARARGS, NULL},
    {"drain", (PyCFunction)engine_drain, METH_NOARGS, NULL},
    {"latest", (PyCFunction)engine_latest, METH_NOARGS, NULL},
    {"state", (PyCFunction)engine_state, METH_NOARGS, NULL},
    {"pen", (PyCFunction)engine_pen, METH_NOARGS, NULL},
    {"saved_load", (PyCFunction)engine_saved_load, METH_VARARGS, NULL},
    {"saved", (PyCFunction)engine_saved, METH_NOARGS, NULL},
    {"set_link", (PyCFunction)engine_set_link, METH_VARARGS, NULL},
    {"link", (PyCFunction)engine_link, METH_NOARGS, NULL},
    {"rows", (PyCFunction)engine_rows, METH_NOARGS, NULL},
    {"token", (PyCFunction)engine_token, METH_NOARGS, NULL},
    {"pending", (PyCFunction)engine_pending, METH_NOARGS, NULL},
    {"set_meta", (PyCFunction)engine_set_meta, METH_VARARGS, NULL},
    {"counters", (PyCFunction)engine_counters, METH_NOARGS, NULL},
    {NULL, NULL, 0, NULL},
};

static PyGetSetDef engine_getset[] = {
    {"stop", (getter)engine_get_stop, NULL, NULL, NULL},
    {"serial", (getter)engine_get_serial, NULL, NULL, NULL},
    {"digest", (getter)engine_get_digest, NULL, NULL, NULL},
    {"address", (getter)engine_get_address, NULL, NULL, NULL},
    {"pending_length", (getter)engine_pending_length, NULL, NULL, NULL},
    {NULL, NULL, NULL, NULL, NULL},
};

static PyTypeObject EngineType = {
    PyVarObject_HEAD_INIT(NULL, 0)
    .tp_name = "_vtengine.Engine",
    .tp_basicsize = sizeof(EngineObject),
    .tp_flags = Py_TPFLAGS_DEFAULT,
    .tp_new = PyType_GenericNew,
    .tp_init = (initproc)engine_init,
    .tp_dealloc = (destructor)engine_dealloc,
    .tp_methods = engine_methods,
    .tp_getset = engine_getset,
};

/* ---- module ----------------------------------------------------------------------------- */

/* set_unicode(index, blocks): install libvt's property tables (arrays of unsigned 16-bit words). */
static PyObject *module_set_unicode(PyObject *self, PyObject *args) {
    (void)self;
    Py_buffer index, blocks;
    if (!PyArg_ParseTuple(args, "y*y*", &index, &blocks))
        return NULL;
    int status = -1;
    if (index.len % 2 == 0 && blocks.len % 2 == 0)
        status = vtp_unicode_set((const uint16_t *)index.buf, (uint32_t)(index.len / 2),
                                 (const uint16_t *)blocks.buf, (uint32_t)(blocks.len / 2));
    PyBuffer_Release(&index);
    PyBuffer_Release(&blocks);
    if (status != 0) {
        PyErr_SetString(PyExc_ValueError, "unicode tables are malformed or differ from the installed ones");
        return NULL;
    }
    Py_RETURN_NONE;
}

static PyObject *module_abi(PyObject *self, PyObject *Py_UNUSED(ignored)) {
    (void)self;
    return PyLong_FromUnsignedLong(vtp_abi_version());
}

static PyObject *module_global_counters(PyObject *self, PyObject *args) {
    (void)self;
    int reset = 0;
    if (!PyArg_ParseTuple(args, "|p", &reset))
        return NULL;
    vtp_counters c;
    vtp_counters_global(&c, reset);
    return counters_dict(&c);
}

/* ---- Row.runs over packed columns ---------------------------------------------------------- */

/* A projection of one packed row into libvt.frame.Run tuples. It reads exactly what the pure
 * Python Row.runs reads through PackedRow (the 16-byte "<IIq" columns, the row palette, the
 * extras of multi-scalar and hyperlinked cells and the used width), so the two agree. */
#define RUNS_CHAR ((1u << 21) - 1u)
#define RUNS_EMPTY 0x110000u
#define RUNS_EXTRA (1u << 25)

static PyObject *runs_name_style, *runs_name_link, *runs_name_text;
/* Executed-path counters, bumped atomically so free-threaded readers agree. */
static uint64_t runs_calls, runs_rows, runs_made, runs_cells;

static int runs_text_room(Py_UCS4 **buf, Py_ssize_t *cap, Py_ssize_t need) {
    if (need <= *cap)
        return 0;
    Py_ssize_t grown = *cap * 2 > need ? *cap * 2 : need;
    Py_UCS4 *bigger = PyMem_Realloc(*buf, (size_t)grown * sizeof **buf);
    if (bigger == NULL) {
        PyErr_NoMemory();
        return -1;
    }
    *buf = bigger;
    *cap = grown;
    return 0;
}

/* Only libvt.frame.Run with the verified slot layout can bypass __init__.
 * Call any other class through the normal constructor. */
static PyObject *runs_make(PyObject *run_type, PyObject *const *args) {
    const Bound *b = bound_get();
    if (b != NULL && b->run_fast && run_type == b->run_type) {
        PyTypeObject *tp = (PyTypeObject *)run_type;
        PyObject *run = tp->tp_alloc(tp, 0);
        if (run == NULL)
            return NULL;
        for (int i = 0; i < RUN_FIELDS; i++) {
            Py_INCREF(args[i]);
            *(PyObject **)((char *)run + b->run_off[i]) = args[i];
        }
        return run;
    }
    return PyObject_Vectorcall(run_type, args, RUN_FIELDS, NULL);
}

static int runs_flush(PyObject *run_type, PyObject *out, Py_ssize_t start, Py_ssize_t stop,
                      const Py_UCS4 *text, Py_ssize_t length, PyObject *style, PyObject *link) {
    PyObject *s0 = PyLong_FromSsize_t(start), *s1 = PyLong_FromSsize_t(stop);
    PyObject *str = PyUnicode_FromKindAndData(PyUnicode_4BYTE_KIND, text, length);
    PyObject *run = NULL;
    if (s0 != NULL && s1 != NULL && str != NULL) {
        PyObject *args[5] = {s0, s1, str, style, link};
        run = runs_make(run_type, args);
    }
    Py_XDECREF(s0);
    Py_XDECREF(s1);
    Py_XDECREF(str);
    if (run == NULL)
        return -1;
    const int status = PyList_Append(out, run);
    Py_DECREF(run);
    return status;
}

/* The style a pen stands for, borrowed: the table keeps the object for as long as the table lives. */
static PyObject *style_borrow(vtp_styles *table, uint32_t id, PyObject *style_factory) {
    PyObject *known = (PyObject *)vtp_style_aux(table, id);
    if (known != NULL)
        return known;
    PyObject *made = style_object(table, id, style_factory);
    if (made == NULL)
        return NULL;
    Py_DECREF(made);
    return made;
}

/* Runs over 16-byte columns. The palette is either a row-local tuple or, when table is set, the
 * engine's own style table indexed by the pens in the columns (a handle projecting in place). */
static PyObject *runs_project(const uint8_t *cols_data, Py_ssize_t cols_len, PyObject *palette,
                              vtp_styles *table, PyObject *style_factory, PyObject *extras,
                              Py_ssize_t used, PyObject *run_type) {
    Py_buffer view;
    view.buf = (void *)cols_data;
    view.len = cols_len;
    PyObject *out = NULL, *result = NULL;
    PyObject *first_style = NULL, *first_link = NULL;
    Py_UCS4 *text = NULL;
    Py_ssize_t cap = 0, length = 0;
    if (used < 0 || (size_t)used * VTP_COLUMN > (size_t)view.len) {
        PyErr_SetString(PyExc_ValueError, "used exceeds the packed columns");
        goto done;
    }
    __atomic_fetch_add(&runs_calls, 1, __ATOMIC_RELAXED);
    __atomic_fetch_add(&runs_rows, 1, __ATOMIC_RELAXED);
    __atomic_fetch_add(&runs_cells, (uint64_t)used, __ATOMIC_RELAXED);
    if (used == 0) {
        result = PyTuple_New(0);
        goto done;
    }
    out = PyList_New(0);
    if (out == NULL || runs_text_room(&text, &cap, used + 8) < 0)
        goto done;
    const uint8_t *data = (const uint8_t *)view.buf;
    const Py_ssize_t plen = table != NULL ? 0 : PyTuple_GET_SIZE(palette);
    Py_ssize_t start = 0;
    int64_t first_pen = -1; /* palette index of the open run's first cell; -1 when it is an extra */
    for (Py_ssize_t i = 0; i < used; i++) {
        uint32_t word, pen;
        memcpy(&word, data + (size_t)i * VTP_COLUMN, 4);
        memcpy(&pen, data + (size_t)i * VTP_COLUMN + 4, 4);
        PyObject *style = NULL, *link = NULL, *extra_text = NULL;
        int owned = 0; /* style and link are new references (an extras cell) */
        if (word & RUNS_EXTRA) {
            PyObject *key = PyLong_FromSsize_t(i), *cell = NULL;
            if (key == NULL)
                goto done;
            if (extras != Py_None) {
#if PY_VERSION_HEX >= 0x030d0000
                const int found = PyDict_GetItemRef(extras, key, &cell);
                if (found < 0) {
                    Py_DECREF(key);
                    goto done;
                }
#else
                cell = PyDict_GetItemWithError(extras, key);
                if (cell == NULL && PyErr_Occurred()) {
                    Py_DECREF(key);
                    goto done;
                }
                Py_XINCREF(cell);
#endif
            }
            if (cell == NULL)
                PyErr_SetObject(PyExc_KeyError, key);
            Py_DECREF(key);
            if (cell == NULL)
                goto done;
            style = PyObject_GetAttr(cell, runs_name_style);
            link = style != NULL ? PyObject_GetAttr(cell, runs_name_link) : NULL;
            extra_text = link != NULL ? PyObject_GetAttr(cell, runs_name_text) : NULL;
            Py_DECREF(cell);
            if (extra_text == NULL) {
                Py_XDECREF(style);
                Py_XDECREF(link);
                goto done;
            }
            owned = 1;
        } else {
            if (table != NULL) {
                style = style_borrow(table, pen, style_factory);
                if (style == NULL)
                    goto done;
            } else {
                if ((Py_ssize_t)pen >= plen) {
                    PyErr_SetString(PyExc_IndexError, "tuple index out of range");
                    goto done;
                }
                style = PyTuple_GET_ITEM(palette, pen);
            }
            link = Py_None;
        }
        if (first_style != NULL) {
            int same;
            if (!owned && first_pen >= 0 && (int64_t)pen == first_pen) {
                same = 1;
            } else {
                same = style == first_style ? 1 : PyObject_RichCompareBool(style, first_style, Py_EQ);
                if (same > 0)
                    same = link == first_link ? 1 : PyObject_RichCompareBool(link, first_link, Py_EQ);
            }
            if (same < 0) {
                if (owned) {
                    Py_DECREF(style);
                    Py_DECREF(link);
                    Py_DECREF(extra_text);
                }
                goto done;
            }
            if (!same) {
                if (runs_flush(run_type, out, start, i, text, length, first_style, first_link) < 0) {
                    if (owned) {
                        Py_DECREF(style);
                        Py_DECREF(link);
                        Py_DECREF(extra_text);
                    }
                    goto done;
                }
                length = 0;
                start = i;
                Py_CLEAR(first_style);
                Py_CLEAR(first_link);
            }
        }
        if (first_style == NULL) {
            if (owned) {
                first_style = style;
                first_link = link;
                style = link = NULL;
                first_pen = -1;
            } else {
                Py_INCREF(style);
                Py_INCREF(link);
                first_style = style;
                first_link = link;
                first_pen = pen;
            }
        } else if (owned) {
            Py_DECREF(style);
            Py_DECREF(link);
        }
        if (extra_text != NULL) {
            const Py_ssize_t n = PyUnicode_GET_LENGTH(extra_text);
            if (runs_text_room(&text, &cap, length + n + (used - i)) < 0 ||
                PyUnicode_AsUCS4(extra_text, text + length, cap - length, 0) == NULL) {
                Py_DECREF(extra_text);
                goto done;
            }
            length += n;
            Py_DECREF(extra_text);
        } else {
            const uint32_t code = word & RUNS_CHAR;
            if (code != RUNS_EMPTY) {
                const uint32_t scalar = code ^ 32u;
                if (scalar > 0x10FFFFu) {
                    PyErr_SetString(PyExc_ValueError, "chr() arg not in range(0x110000)");
                    goto done;
                }
                text[length++] = (Py_UCS4)scalar;
            }
        }
    }
    if (runs_flush(run_type, out, start, used, text, length, first_style, first_link) < 0)
        goto done;
    __atomic_fetch_add(&runs_made, (uint64_t)PyList_GET_SIZE(out), __ATOMIC_RELAXED);
    result = PyList_AsTuple(out);
done:
    Py_XDECREF(first_style);
    Py_XDECREF(first_link);
    Py_XDECREF(out);
    PyMem_Free(text);
    return result;
}

static PyObject *module_runs(PyObject *self, PyObject *const *args, Py_ssize_t nargs) {
    (void)self;
    if (nargs != 5) {
        PyErr_SetString(PyExc_TypeError, "runs(data, palette, extras, used, run_type)");
        return NULL;
    }
    PyObject *palette = args[1], *extras = args[2];
    if (!PyTuple_Check(palette) || (extras != Py_None && !PyDict_Check(extras))) {
        PyErr_SetString(PyExc_TypeError, "runs wants a palette tuple and an extras dict or None");
        return NULL;
    }
    const Py_ssize_t used = PyLong_AsSsize_t(args[3]);
    if (used == -1 && PyErr_Occurred())
        return NULL;
    Py_buffer view;
    if (PyObject_GetBuffer(args[0], &view, PyBUF_SIMPLE) < 0)
        return NULL;
    PyObject *result =
        runs_project((const uint8_t *)view.buf, view.len, palette, NULL, NULL, extras, used, args[4]);
    PyBuffer_Release(&view);
    return result;
}

static PyObject *module_runs_counters(PyObject *self, PyObject *args) {
    (void)self;
    int reset = 0;
    if (!PyArg_ParseTuple(args, "|p", &reset))
        return NULL;
    PyObject *d = Py_BuildValue(
        "{s:K,s:K,s:K,s:K}", "calls", (unsigned long long)__atomic_load_n(&runs_calls, __ATOMIC_RELAXED),
        "rows", (unsigned long long)__atomic_load_n(&runs_rows, __ATOMIC_RELAXED), "runs",
        (unsigned long long)__atomic_load_n(&runs_made, __ATOMIC_RELAXED), "cells",
        (unsigned long long)__atomic_load_n(&runs_cells, __ATOMIC_RELAXED));
    if (reset) {
        __atomic_store_n(&runs_calls, 0, __ATOMIC_RELAXED);
        __atomic_store_n(&runs_rows, 0, __ATOMIC_RELAXED);
        __atomic_store_n(&runs_made, 0, __ATOMIC_RELAXED);
        __atomic_store_n(&runs_cells, 0, __ATOMIC_RELAXED);
    }
    return d;
}

/* ---- Lazy native row handles ---------------------------------------------------------------- */

/* A row returned by Snapshot.rows or the history views is a PackedRow whose columns stay in
 * engine memory. The handle holds one reference on the immutable native row and one on the style
 * table its pens index, so held frames stay valid after the engine moves on: the engine recycles a
 * row only when it holds the sole reference. Runs, text and the metrics project from that memory;
 * the packed bytes and the palette are built only by materialize(). The Python row is not cached on
 * the native row (that would be a reference cycle through the handle); what is cached there is the
 * runs tuple, which holds no row. */
typedef struct {
    PyObject_HEAD
    vtp_row *row;
    vtp_styles *table;
    uint32_t cols;
    uint32_t archived; /* a history row: materialized columns are compressed as Python archives them */
} HandleObject;

static PyTypeObject HandleType;

/* Executed-path counters, bumped atomically so free-threaded readers agree. ctr_ext_runs counts the runs
 * projections of rows with multi-scalar or hyperlinked cells, which go through materialize. */
static uint64_t ctr_made, ctr_materialized, ctr_runs, ctr_runs_hit, ctr_text, ctr_ext_runs;

static PyObject *hb_minus_one, *hb_empty;
static const char *const hb_names[HB_SLOTS] = {"_packed", "_native", "_metrics", "wrapped",
                                               "identity", "_byte_charge", "_crop_origin",
                                               "_reflow_glyph"};
#if PY_VERSION_HEX >= 0x030d0000
static PyMutex bind_mutex;
#endif

/* The offset of one T_OBJECT_EX slot of a type, or -1. */
static Py_ssize_t slot_offset(PyObject *type, const char *name) {
    PyTypeObject *tp = (PyTypeObject *)type;
    PyObject *d = PyObject_GetAttrString(type, name);
    Py_ssize_t off = -1;
    if (d == NULL) {
        PyErr_Clear();
    } else if (Py_TYPE(d) == &PyMemberDescr_Type) {
        PyMemberDef *m = ((PyMemberDescrObject *)d)->d_member;
        if (m->type == Py_T_OBJECT_EX && m->offset >= (Py_ssize_t)sizeof(PyObject) &&
            m->offset + (Py_ssize_t)sizeof(PyObject *) <= tp->tp_basicsize)
            off = m->offset;
    }
    Py_XDECREF(d);
    return off;
}

static int handle_resolve(PyObject *row_type, Py_ssize_t *off) {
    PyTypeObject *tp = (PyTypeObject *)row_type;
    int ok = PyType_Check(row_type) && tp->tp_new == PyBaseObject_Type.tp_new && tp->tp_dictoffset == 0 &&
             tp->tp_alloc != NULL;
    for (int i = 0; ok && i < HB_SLOTS; i++)
        ok = (off[i] = slot_offset(row_type, hb_names[i])) >= 0;
    return ok;
}

/* A frozen slots dataclass whose fields are exactly `names`, in that order, with no __post_init__ of
 * its own, the way libvt defines Run (when post is 0) and Style (post is 1: the one __post_init__ only
 * converts inputs the engine never hands it). The offsets come back in field order. */
static int dataclass_resolve(PyObject *type, const char *const *names, int n, int post, Py_ssize_t *off) {
    PyTypeObject *tp = (PyTypeObject *)type;
    if (!PyType_Check(type) || tp->tp_new != PyBaseObject_Type.tp_new ||
        tp->tp_basicsize != (Py_ssize_t)(sizeof(PyObject) + (size_t)n * sizeof(PyObject *)) ||
        tp->tp_dictoffset != 0 || tp->tp_weaklistoffset != 0 || tp->tp_alloc == NULL)
        return 0;
    PyObject *match = PyObject_GetAttrString(type, "__match_args__");
    int ok = match != NULL && PyTuple_Check(match) && PyTuple_GET_SIZE(match) == n;
    if (match == NULL)
        PyErr_Clear();
    for (int i = 0; ok && i < n; i++) {
        PyObject *item = PyTuple_GET_ITEM(match, i);
        ok = PyUnicode_Check(item) && PyUnicode_CompareWithASCIIString(item, names[i]) == 0;
    }
    Py_XDECREF(match);
    if (ok && !post) {
        PyObject *hook = PyObject_GetAttrString(type, "__post_init__");
        if (hook != NULL) {
            Py_DECREF(hook);
            ok = 0;
        } else {
            PyErr_Clear();
        }
    }
    for (int i = 0; ok && i < n; i++) {
        /* CPython lays slots out in sorted name order, so the offsets are looked up by name; the
         * declaration order is what __match_args__ just confirmed. */
        off[i] = slot_offset(type, names[i]);
        ok = off[i] >= 0;
        for (int j = 0; ok && j < i; j++)
            ok = off[j] != off[i];
    }
    return ok;
}

/* The attribute `name` of module `module`, as a new reference, or NULL with no error set. */
static PyObject *module_attr(const char *module, const char *name) {
    PyObject *m = PyImport_ImportModule(module);
    if (m == NULL) {
        PyErr_Clear();
        return NULL;
    }
    PyObject *value = PyObject_GetAttrString(m, name);
    Py_DECREF(m);
    if (value == NULL)
        PyErr_Clear();
    return value;
}

static int is_library_class(PyObject *type, const char *module, const char *name) {
    PyObject *known = module_attr(module, name);
    const int same = known != NULL && known == type;
    Py_XDECREF(known);
    return same;
}

/* Resolve the Style construction kit from (Style, RGB, Indexed, AnsiColor, UnderlineStyle), or NULL with no
 * error set when the engine should leave Style construction to the factory. */
static StyleKit *kit_resolve(PyObject *classes) {
    static const char *const names[STYLE_FIELDS] = {"fg",   "bg",     "underline", "underline_color",
                                                    "bold", "dim",    "italic",    "blink",
                                                    "reverse", "conceal", "strike",    "overline"};
    if (classes == NULL || !PyTuple_Check(classes) || PyTuple_GET_SIZE(classes) != 5)
        return NULL;
    PyObject *style = PyTuple_GET_ITEM(classes, 0), *rgb = PyTuple_GET_ITEM(classes, 1);
    PyObject *indexed = PyTuple_GET_ITEM(classes, 2), *ansi = PyTuple_GET_ITEM(classes, 3);
    PyObject *underline = PyTuple_GET_ITEM(classes, 4);
    StyleKit *k = calloc(1, sizeof *k);
    if (k == NULL)
        return NULL;
    if (!is_library_class(style, "libvt.style", "Style") || !is_library_class(rgb, "libvt.style", "RGB") ||
        !is_library_class(indexed, "libvt.style", "Indexed") ||
        !is_library_class(ansi, "libvt.style", "AnsiColor") ||
        !is_library_class(underline, "libvt.style", "UnderlineStyle") ||
        !dataclass_resolve(style, names, STYLE_FIELDS, 1, k->off) || !PyType_Check(rgb) ||
        !PyType_IsSubtype((PyTypeObject *)rgb, &PyTuple_Type)) {
        free(k);
        return NULL;
    }
    for (long i = 0; i < 16; i++) {
        PyObject *n = PyLong_FromLong(i);
        k->ansi[i] = n != NULL ? PyObject_CallOneArg(ansi, n) : NULL;
        Py_XDECREF(n);
        if (k->ansi[i] == NULL)
            goto fail;
    }
    for (long i = 0; i < 6; i++) {
        PyObject *n = PyLong_FromLong(i);
        k->underline[i] = n != NULL ? PyObject_CallOneArg(underline, n) : NULL;
        Py_XDECREF(n);
        if (k->underline[i] == NULL)
            goto fail;
    }
    k->type = (PyTypeObject *)Py_NewRef(style);
    k->rgb = Py_NewRef(rgb);
    k->indexed = Py_NewRef(indexed);
    return k;
fail:
    PyErr_Clear();
    for (int i = 0; i < 16; i++)
        Py_XDECREF(k->ansi[i]);
    for (int i = 0; i < 6; i++)
        Py_XDECREF(k->underline[i]);
    free(k);
    return NULL;
}

static PyObject *module_bind(PyObject *self, PyObject *args) {
    (void)self;
    PyObject *row_type, *run_type, *style_factory, *cell_factory, *classes = NULL;
    if (!PyArg_ParseTuple(args, "OOOO|O", &row_type, &run_type, &style_factory, &cell_factory, &classes))
        return NULL;
    if (!PyType_Check(row_type) || !PyType_Check(run_type)) {
        PyErr_SetString(PyExc_TypeError, "bind wants the PackedRow and Run classes");
        return NULL;
    }
    if (classes == Py_None)
        classes = NULL;
#if PY_VERSION_HEX >= 0x030d0000
    PyMutex_Lock(&bind_mutex);
#endif
    PyObject *result = NULL;
    const Bound *old = bound_get();
    const int has_classes = classes != NULL && PyTuple_Check(classes) && PyTuple_GET_SIZE(classes) == 5;
    if (old != NULL && old->row_type == row_type && old->run_type == run_type &&
        old->style_factory == style_factory && old->cell_factory == cell_factory &&
        (old->style != NULL ? has_classes && old->style->type == (PyTypeObject *)PyTuple_GET_ITEM(classes, 0)
                            : !has_classes)) {
        result = PyBool_FromLong(old->row_fast);
        goto out;
    }
    if (hb_minus_one == NULL) {
        hb_minus_one = PyLong_FromLong(-1);
        hb_empty = PyUnicode_FromString("");
        if (hb_minus_one == NULL || hb_empty == NULL)
            goto out;
    }
    Bound *nb = calloc(1, sizeof *nb);
    if (nb == NULL) {
        PyErr_NoMemory();
        goto out;
    }
    static const char *const run_names[RUN_FIELDS] = {"start", "stop", "text", "style", "hyperlink"};
    nb->row_fast = handle_resolve(row_type, nb->row_off);
    nb->run_fast = is_library_class(run_type, "libvt.frame", "Run") &&
                   dataclass_resolve(run_type, run_names, RUN_FIELDS, 0, nb->run_off);
    nb->style = kit_resolve(classes);
    nb->compress = module_attr("zlib", "compress");
    nb->row_type = Py_NewRef(row_type);
    nb->run_type = Py_NewRef(run_type);
    nb->style_factory = Py_NewRef(style_factory);
    nb->cell_factory = Py_NewRef(cell_factory);
    __atomic_store_n(&bound_state, nb, __ATOMIC_RELEASE); /* the old block stays: a reader may hold it */
    result = PyBool_FromLong(nb->row_fast);
out:
#if PY_VERSION_HEX >= 0x030d0000
    PyMutex_Unlock(&bind_mutex);
#endif
    return result;
}

/* The per-native-row cache, owned by the row (its aux slot): the runs tuple, and a weak reference to
 * the Python row last made for each form of it (viewport and archive), so an unchanged row read again
 * while a frame holds it is the same object, as with the Python engine. It holds no strong reference
 * back to the row. The two forms are two objects unless Python would not compress the row: there
 * PackedRow.archived() returns the row itself, and a checkpoint writes one object where it would
 * otherwise write two. */
typedef struct {
    PyObject_HEAD
#if defined(Py_GIL_DISABLED) && PY_VERSION_HEX >= 0x030d0000
    PyMutex mu;
#endif
    PyObject *runs;
    PyObject *wref[2]; /* the viewport form, the archived form */
} CacheObject;

static PyTypeObject CacheType;

#if defined(Py_GIL_DISABLED) && PY_VERSION_HEX >= 0x030d0000
#define CACHE_LOCK(c) PyMutex_Lock(&(c)->mu)
#define CACHE_UNLOCK(c) PyMutex_Unlock(&(c)->mu)
#else
#define CACHE_LOCK(c) ((void)0)
#define CACHE_UNLOCK(c) ((void)0)
#endif

static void cache_dealloc(CacheObject *self) {
    Py_XDECREF(self->runs);
    Py_XDECREF(self->wref[0]);
    Py_XDECREF(self->wref[1]);
    PyObject_Free(self);
}

#define IS_CACHE(o) ((o) != NULL && Py_IS_TYPE((PyObject *)(o), &CacheType))

static CacheObject *cache_lookup(vtp_row *row) {
    void *a = vtp_row_aux(row);
    if (IS_CACHE(a))
        return (CacheObject *)a;
    a = vtp_row_aux2(row);
    return IS_CACHE(a) ? (CacheObject *)a : NULL;
}

static void cache_set_row(CacheObject *c, PyObject *row, int form);

/* A row the host loaded from Python keeps that Python row in its aux slot. The cache must know it as the viewport
 * form: a compact copy of the row reads that form from the cache. */
static void cache_adopt_host_rows(CacheObject *c, vtp_row *row) {
    void *host = vtp_row_aux(row);
    if (host != NULL && !IS_CACHE(host))
        cache_set_row(c, (PyObject *)host, 0);
}

/* The row's cache, made if a slot is free (borrowed; the row owns it), else NULL. */
static CacheObject *cache_acquire(vtp_row *row) {
    CacheObject *known = cache_lookup(row);
    if (known != NULL)
        return known;
    CacheObject *made = PyObject_New(CacheObject, &CacheType);
    if (made == NULL) {
        PyErr_Clear();
        return NULL;
    }
#if defined(Py_GIL_DISABLED) && PY_VERSION_HEX >= 0x030d0000
    made->mu = (PyMutex){0};
#endif
    made->runs = NULL;
    made->wref[0] = made->wref[1] = NULL;
    cache_adopt_host_rows(made, row);
    void *winner = vtp_row_aux_install(row, made); /* the row keeps our reference when it wins */
    if (winner == (void *)made)
        return made;
    if (IS_CACHE(winner)) {
        Py_DECREF(made);
        return (CacheObject *)winner;
    }
    winner = vtp_row_aux2_install(row, made);
    if (winner == (void *)made)
        return made;
    Py_DECREF(made);
    return IS_CACHE(winner) ? (CacheObject *)winner : NULL;
}

static PyObject *cache_get_row(CacheObject *c, int form) {
    CACHE_LOCK(c);
    PyObject *w = Py_XNewRef(c->wref[form]);
    CACHE_UNLOCK(c);
    if (w == NULL)
        return NULL;
    PyObject *row = NULL;
#if PY_VERSION_HEX >= 0x030d0000
    if (PyWeakref_GetRef(w, &row) < 0)
        PyErr_Clear();
#else
    row = PyWeakref_GetObject(w);
    if (row == Py_None)
        row = NULL;
    Py_XINCREF(row);
#endif
    Py_DECREF(w);
    return row;
}

static void cache_set_row(CacheObject *c, PyObject *row, int form) {
    PyObject *w = PyWeakref_NewRef(row, NULL);
    if (w == NULL) {
        PyErr_Clear();
        return;
    }
    CACHE_LOCK(c);
    PyObject *old = c->wref[form];
    c->wref[form] = w;
    CACHE_UNLOCK(c);
    Py_XDECREF(old);
}

static PyTypeObject CacheType = {
    PyVarObject_HEAD_INIT(NULL, 0)
    .tp_name = "_vtengine.RowCache",
    .tp_basicsize = sizeof(CacheObject),
    .tp_flags = Py_TPFLAGS_DEFAULT,
    .tp_dealloc = (destructor)cache_dealloc,
};

static void handle_dealloc(HandleObject *self) {
    vtp_row_release(self->row);
    vtp_styles_release(self->table);
    PyObject_Free(self);
}

/* A compact copy of a row shares the row's cache, made now when the row has none, so the frame's Python
 * row and the history's meet in one cache and Python's sharing rules apply. */
static void *aux_share_cache(vtp_row *row) {
    CacheObject *cache = cache_acquire(row);
    if (cache == NULL)
        return NULL;
    Py_INCREF((PyObject *)cache);
    return cache;
}

/* Whether Python's PackedRow.archived() would return the row itself: its packed columns do not shrink
 * under zlib level 1 (the tiny rows, mostly). 1 yes, 0 no, -1 with an error set. */
static int row_form_is_shared(vtp_row *row, vtp_styles *table, uint32_t cols, const Bound *b) {
    PyObject *bytes, *styles, *extras;
    if (b->compress == NULL)
        return 0;
    if (materialize_row(row, table, cols, b->style_factory, b->cell_factory, &bytes, &styles, &extras) < 0)
        return -1;
    Py_DECREF(styles);
    Py_XDECREF(extras);
    PyObject *level = PyLong_FromLong(1);
    PyObject *encoded = level != NULL ? PyObject_CallFunctionObjArgs(b->compress, bytes, level, NULL) : NULL;
    Py_XDECREF(level);
    int shared = -1;
    if (encoded != NULL) {
        shared = PyBytes_GET_SIZE(encoded) >= PyBytes_GET_SIZE(bytes);
        Py_DECREF(encoded);
    }
    Py_DECREF(bytes);
    return shared;
}

static PyObject *handle_row(vtp_row *row, vtp_styles *table, uint32_t cols, int archived) {
    const Bound *b = bound_get();
    if (b == NULL) {
        PyErr_SetString(PyExc_RuntimeError, "row handles are not bound");
        return NULL;
    }
    /* A row the host loaded from Python keeps the Python row it came from (aux, or aux2 for the
     * archived form), so its identity and caches survive a round trip. The runs memo is a tuple. */
    PyObject *known = (PyObject *)(archived ? vtp_row_aux2(row) : vtp_row_aux(row));
    if (known != NULL && !IS_CACHE(known))
        return Py_NewRef(known);
    CacheObject *cache = cache_acquire(row);
    const int form = archived != 0;
    if (cache != NULL) {
        PyObject *again = cache_get_row(cache, form);
        if (again != NULL)
            return again;
        /* The other form of this row is alive: Python shares it when the row does not compress. */
        PyObject *other = cache_get_row(cache, !form);
        if (other != NULL) {
            const int same = row_form_is_shared(row, table, cols, b);
            if (same < 0) {
                Py_DECREF(other);
                return NULL;
            }
            if (same) {
                cache_set_row(cache, other, form);
                return other;
            }
            Py_DECREF(other);
        }
    }
    HandleObject *h = PyObject_New(HandleObject, &HandleType);
    if (h == NULL)
        return NULL;
    vtp_row_retain(row);
    vtp_styles_retain(table);
    h->row = row;
    h->table = table;
    h->cols = cols;
    h->archived = (uint32_t)archived;
    __atomic_fetch_add(&ctr_made, 1, __ATOMIC_RELAXED);
    PyObject *wrapped = vtp_row_wrapped(row) ? Py_True : Py_False;
    PyObject *identity = PyLong_FromUnsignedLongLong((unsigned long long)vtp_row_identity(row));
    if (identity == NULL) {
        Py_DECREF(h);
        return NULL;
    }
    PyObject *made;
    if (b->row_fast) {
        PyTypeObject *tp = (PyTypeObject *)b->row_type;
        made = tp->tp_alloc(tp, 0);
        if (made == NULL) {
            Py_DECREF(identity);
            Py_DECREF(h);
            return NULL;
        }
        PyObject *values[HB_SLOTS] = {Py_None, (PyObject *)h, Py_None, wrapped, identity,
                                      hb_minus_one, Py_None, hb_empty};
        for (int i = 0; i < HB_SLOTS; i++) {
            Py_INCREF(values[i]);
            *(PyObject **)((char *)made + b->row_off[i]) = values[i];
        }
        Py_DECREF(identity);
        Py_DECREF(h);
        if (cache != NULL)
            cache_set_row(cache, made, form);
        return made;
    }
    made = PyObject_CallMethod(b->row_type, "_from_native", "OOO", (PyObject *)h, wrapped, identity);
    Py_DECREF(identity);
    Py_DECREF(h);
    if (made != NULL && cache != NULL)
        cache_set_row(cache, made, form);
    return made;
}

/* The 16-byte cells of a row: engine memory, or an expansion of a compact row into *scratch. */
static const uint8_t *handle_cells(HandleObject *self, uint32_t *cells, uint8_t **scratch) {
    const uint8_t *data = vtp_row_data(self->row, cells);
    if (data != NULL || *cells == 0)
        return data;
    *scratch = PyMem_Malloc((size_t)*cells * VTP_COLUMN);
    if (*scratch == NULL) {
        PyErr_NoMemory();
        return NULL;
    }
    vtp_row_copy(self->row, *scratch);
    return *scratch;
}

static PyObject *handle_materialize(HandleObject *self, PyObject *Py_UNUSED(ignored)) {
    PyObject *bytes, *styles, *extras;
    const Bound *b = bound_get();
    if (materialize_row(self->row, self->table, self->cols, b->style_factory, b->cell_factory,
                        &bytes, &styles, &extras) < 0)
        return NULL;
    __atomic_fetch_add(&ctr_materialized, 1, __ATOMIC_RELAXED);
    const int check = (vtp_row_flags(self->row) & VTP_ROW_WIDE) != 0;
    return Py_BuildValue("NNNO", bytes, styles, extras != NULL ? extras : Py_NewRef(Py_None),
                         check ? Py_True : Py_False);
}

static PyObject *handle_metrics(HandleObject *self, PyObject *Py_UNUSED(ignored)) {
    uint32_t used = 0, written = 0;
    vtp_row_metrics(self->row, &used, &written);
    return Py_BuildValue("(IIK)", used, written,
                         (unsigned long long)vtp_row_charge(self->row, self->cols));
}

static PyObject *handle_same(HandleObject *self, PyObject *other) {
    if (Py_TYPE(other) != &HandleType)
        Py_RETURN_FALSE;
    return PyBool_FromLong(((HandleObject *)other)->row == self->row);
}

/* Text of the first stop columns as PackedCells.text reads it. */
static PyObject *handle_text(HandleObject *self, PyObject *args) {
    Py_ssize_t stop;
    int display;
    if (!PyArg_ParseTuple(args, "np", &stop, &display))
        return NULL;
    if (stop < 0 || stop > (Py_ssize_t)self->cols) {
        PyErr_SetString(PyExc_ValueError, "text stop outside the row");
        return NULL;
    }
    __atomic_fetch_add(&ctr_text, 1, __ATOMIC_RELAXED);
    uint32_t cells = 0;
    const uint8_t *data = vtp_row_data(self->row, &cells);
    const uint32_t flags = vtp_row_flags(self->row);
    if (data == NULL || !(flags & VTP_ROW_UNI)) {
        PyObject *line = PyUnicode_New(stop, 127);
        if (line == NULL)
            return NULL;
        Py_UCS1 *dst = PyUnicode_1BYTE_DATA(line);
        Py_ssize_t n = stop < (Py_ssize_t)cells ? stop : (Py_ssize_t)cells;
        if (data == NULL) {
            uint32_t length = 0;
            const uint8_t *text = vtp_row_text(self->row, &length);
            if (n > (Py_ssize_t)length)
                n = (Py_ssize_t)length;
            if (n > 0)
                memcpy(dst, text, (size_t)n);
        } else {
            for (Py_ssize_t i = 0; i < n; i++) {
                uint32_t word;
                memcpy(&word, data + (size_t)i * VTP_COLUMN, 4);
                dst[i] = (Py_UCS1)((word & 0x7fu) ^ 32u);
            }
        }
        if (stop > n)
            memset(dst + n, ' ', (size_t)(stop - n));
        return line;
    }
    const uint32_t nexts = vtp_row_ext_count(self->row);
    Py_UCS4 *buf = PyMem_Malloc(sizeof *buf * ((size_t)stop + (size_t)nexts * VTP_EXT_TEXT + 1));
    if (buf == NULL)
        return PyErr_NoMemory();
    size_t n = 0;
    int wide = 0;
    for (Py_ssize_t i = 0; i < stop; i++) {
        if (i >= (Py_ssize_t)cells) {
            buf[n++] = ' ';
            continue;
        }
        uint32_t word;
        memcpy(&word, data + (size_t)i * VTP_COLUMN, 4);
        const uint32_t role = (word >> 21) & 3u;
        /* A wrap spacer that completes a wide glyph occupies its second column. */
        const int blank = display && role == VTP_ROLE_SPACER && !wide;
        wide = role == VTP_ROLE_WIDE;
        if (blank) {
            buf[n++] = ' ';
        } else if (word & (1u << 25)) {
            for (uint32_t k = 0; k < nexts; k++) {
                uint32_t col, len;
                const uint8_t *text;
                vtp_row_ext(self->row, k, &col, &text, &len);
                if (col != (uint32_t)i)
                    continue;
                PyObject *part = PyUnicode_DecodeUTF8((const char *)text, (Py_ssize_t)len, "strict");
                if (part == NULL) {
                    PyMem_Free(buf);
                    return NULL;
                }
                for (Py_ssize_t m = 0; m < PyUnicode_GET_LENGTH(part); m++)
                    buf[n++] = PyUnicode_READ_CHAR(part, m);
                Py_DECREF(part);
            }
        } else {
            const uint32_t code = word & 0x1fffffu;
            if (code != 0x110000u)
                buf[n++] = code ^ 32u;
        }
    }
    PyObject *line = PyUnicode_FromKindAndData(PyUnicode_4BYTE_KIND, buf, (Py_ssize_t)n);
    PyMem_Free(buf);
    return line;
}

/* Row.runs: the cached tuple on the native row, else a projection straight from engine memory (a
 * row with multi-scalar or hyperlinked cells goes through materialize, which holds their Cells).
 * The tuple is kept on the native row only while its estimated size, about 128 bytes a run, is
 * within the row's logical charge. */
static PyObject *handle_runs(HandleObject *self, PyObject *Py_UNUSED(ignored)) {
    __atomic_fetch_add(&ctr_runs, 1, __ATOMIC_RELAXED);
    CacheObject *cache = cache_lookup(self->row);
    if (cache != NULL) {
        PyObject *known = __atomic_load_n(&cache->runs, __ATOMIC_ACQUIRE);
        if (known != NULL) {
            __atomic_fetch_add(&ctr_runs_hit, 1, __ATOMIC_RELAXED);
            return Py_NewRef(known);
        }
    }
    uint32_t used = 0, written = 0;
    vtp_row_metrics(self->row, &used, &written);
    PyObject *result;
    const Bound *b = bound_get();
    if (vtp_row_ext_count(self->row) != 0) {
        PyObject *bytes, *styles, *extras;
        __atomic_fetch_add(&ctr_ext_runs, 1, __ATOMIC_RELAXED);
        if (materialize_row(self->row, self->table, self->cols, b->style_factory, b->cell_factory,
                            &bytes, &styles, &extras) < 0)
            return NULL;
        result = runs_project((const uint8_t *)PyBytes_AS_STRING(bytes), PyBytes_GET_SIZE(bytes),
                              styles, NULL, NULL, extras != NULL ? extras : Py_None, used,
                              b->run_type);
        Py_DECREF(bytes);
        Py_DECREF(styles);
        Py_XDECREF(extras);
    } else {
        uint32_t cells = 0;
        uint8_t *scratch = NULL;
        const uint8_t *data = handle_cells(self, &cells, &scratch);
        if (data == NULL && cells != 0)
            return NULL;
        if (used > cells) {
            /* Cells past the occupied ones read as zero: pad a copy so the projection sees them. */
            uint8_t *padded = PyMem_Calloc((size_t)used, VTP_COLUMN);
            if (padded == NULL)
                return PyErr_NoMemory();
            if (cells != 0)
                memcpy(padded, data, (size_t)cells * VTP_COLUMN);
            PyMem_Free(scratch);
            scratch = padded;
            data = padded;
            cells = used;
        }
        static const uint8_t none[1];
        result = runs_project(data != NULL ? data : none, (Py_ssize_t)cells * VTP_COLUMN, NULL,
                              self->table, b->style_factory, Py_None, used, b->run_type);
        PyMem_Free(scratch);
    }
    if (result == NULL)
        return NULL;
    /* Keep the tuple on the native row only while its estimated size, about 128 bytes a run, is
     * within the row's logical charge. */
    if (cache != NULL &&
        (unsigned long long)PyTuple_GET_SIZE(result) * 128ull <= vtp_row_charge(self->row, self->cols)) {
        Py_INCREF(result); /* the cache's reference, kept only if this thread wins */
        PyObject *expected = NULL;
        if (!__atomic_compare_exchange_n(&cache->runs, &expected, result, 0, __ATOMIC_ACQ_REL,
                                         __ATOMIC_ACQUIRE)) {
            Py_DECREF(result); /* the cache's reference */
            Py_DECREF(result); /* ours */
            return Py_NewRef(expected);
        }
    }
    return result;
}

static PyObject *handle_cols_get(HandleObject *self, void *closure) {
    (void)closure;
    return PyLong_FromUnsignedLong(self->cols);
}

static PyMethodDef handle_methods[] = {
    {"materialize", (PyCFunction)handle_materialize, METH_NOARGS,
     "Return (bytes, palette, extras or None, needs_width_check) for the native row."},
    {"metrics", (PyCFunction)handle_metrics, METH_NOARGS, "Return (used, written, charge)."},
    {"same", (PyCFunction)handle_same, METH_O, "True when the other handle names the same native row."},
    {"text", (PyCFunction)handle_text, METH_VARARGS, "text(stop, display) over the engine's cells."},
    {"runs", (PyCFunction)handle_runs, METH_NOARGS, "Run tuple projected from engine memory."},
    {NULL, NULL, 0, NULL},
};

static PyObject *handle_archived_get(HandleObject *self, void *closure) {
    (void)closure;
    return PyBool_FromLong(self->archived);
}

static PyGetSetDef handle_getset[] = {
    {"archived", (getter)handle_archived_get, NULL, "True for a history row.", NULL},
    {"cols", (getter)handle_cols_get, NULL, "Columns of the row.", NULL},
    {NULL, NULL, NULL, NULL, NULL},
};

static PyTypeObject HandleType = {
    PyVarObject_HEAD_INIT(NULL, 0)
    .tp_name = "_vtengine.RowHandle",
    .tp_basicsize = sizeof(HandleObject),
    .tp_flags = Py_TPFLAGS_DEFAULT,
    .tp_dealloc = (destructor)handle_dealloc,
    .tp_methods = handle_methods,
    .tp_getset = handle_getset,
};

static PyObject *module_handle_counters(PyObject *self, PyObject *args) {
    (void)self;
    int reset = 0;
    if (!PyArg_ParseTuple(args, "|p", &reset))
        return NULL;
    PyObject *d = Py_BuildValue(
        "{s:K,s:K,s:K,s:K,s:K,s:K,s:K,s:K}", "made", (unsigned long long)__atomic_load_n(&ctr_made, __ATOMIC_RELAXED),
        "materialized", (unsigned long long)__atomic_load_n(&ctr_materialized, __ATOMIC_RELAXED),
        "runs", (unsigned long long)__atomic_load_n(&ctr_runs, __ATOMIC_RELAXED), "runs_hit",
        (unsigned long long)__atomic_load_n(&ctr_runs_hit, __ATOMIC_RELAXED), "text",
        (unsigned long long)__atomic_load_n(&ctr_text, __ATOMIC_RELAXED), "ext_runs",
        (unsigned long long)__atomic_load_n(&ctr_ext_runs, __ATOMIC_RELAXED), "styles_c",
        (unsigned long long)__atomic_load_n(&ctr_styles_c, __ATOMIC_RELAXED), "styles_py",
        (unsigned long long)__atomic_load_n(&ctr_styles_py, __ATOMIC_RELAXED));
    if (reset) {
        __atomic_store_n(&ctr_made, 0, __ATOMIC_RELAXED);
        __atomic_store_n(&ctr_materialized, 0, __ATOMIC_RELAXED);
        __atomic_store_n(&ctr_runs, 0, __ATOMIC_RELAXED);
        __atomic_store_n(&ctr_runs_hit, 0, __ATOMIC_RELAXED);
        __atomic_store_n(&ctr_text, 0, __ATOMIC_RELAXED);
        __atomic_store_n(&ctr_ext_runs, 0, __ATOMIC_RELAXED);
        __atomic_store_n(&ctr_styles_c, 0, __ATOMIC_RELAXED);
        __atomic_store_n(&ctr_styles_py, 0, __ATOMIC_RELAXED);
    }
    return d;
}

/* make_style(fg, bg, underline_color, attrs): the Style the engine hands readers, built the same way. */
static PyObject *module_make_style(PyObject *self, PyObject *args) {
    (void)self;
    vtp_style st;
    if (!PyArg_ParseTuple(args, "IIII", &st.fg, &st.bg, &st.underline_color, &st.attrs))
        return NULL;
    if (bound_get() == NULL) {
        PyErr_SetString(PyExc_RuntimeError, "row handles are not bound");
        return NULL;
    }
    return style_make(&st, NULL);
}

/* bound_info(): which fast paths bind() verified. */
static PyObject *module_bound_info(PyObject *self, PyObject *Py_UNUSED(ignored)) {
    (void)self;
    const Bound *b = bound_get();
    if (b == NULL)
        Py_RETURN_NONE;
    return Py_BuildValue("{s:O,s:O,s:O}", "row", b->row_fast ? Py_True : Py_False, "run",
                         b->run_fast ? Py_True : Py_False, "style", b->style != NULL ? Py_True : Py_False);
}

static PyMethodDef module_methods[] = {
    {"make_style", module_make_style, METH_VARARGS, "The Style an engine style stands for, built in C."},
    {"bound_info", module_bound_info, METH_NOARGS, "Which handle fast paths bind() verified."},
    {"runs", (PyCFunction)(void (*)(void))module_runs, METH_FASTCALL,
     "Row.runs over packed columns: runs(data, palette, extras, used, run_type)."},
    {"bind", module_bind, METH_VARARGS, "Bind PackedRow, Run and the style and cell factories for row handles."},
    {"handle_counters", module_handle_counters, METH_VARARGS, "Executed row-handle counters."},
    {"runs_counters", module_runs_counters, METH_VARARGS, "Executed Row.runs projection counters."},
    {"global_counters", module_global_counters, METH_VARARGS, "Process-wide engine counters."},
    {"abi_version", module_abi, METH_NOARGS, "ABI version reported by the loaded libvtengine."},
    {"set_unicode", module_set_unicode, METH_VARARGS, "Install libvt's Unicode property tables."},
    {NULL, NULL, 0, NULL},
};

#if PY_VERSION_HEX >= 0x030d0000
static PyMutex init_mutex;
#endif
static int types_ready;

/* The static types are shared by every execution of this module; ready them once. */
static int ready_types(void) {
    int status = 0;
#if PY_VERSION_HEX >= 0x030d0000
    PyMutex_Lock(&init_mutex);
#endif
    if (!types_ready) {
        if (PyType_Ready(&EngineType) < 0 || PyType_Ready(&SnapType) < 0 ||
            PyType_Ready(&HistType) < 0 || PyType_Ready(&HandleType) < 0 || PyType_Ready(&CacheType) < 0)
            status = -1;
        else
            types_ready = 1;
    }
#if PY_VERSION_HEX >= 0x030d0000
    PyMutex_Unlock(&init_mutex);
#endif
    return status;
}

static int exec_module(PyObject *m) {
    if (ready_types() < 0)
        return -1;
    if (runs_name_style == NULL) {
        runs_name_style = PyUnicode_InternFromString("style");
        runs_name_link = PyUnicode_InternFromString("hyperlink");
        runs_name_text = PyUnicode_InternFromString("text");
        if (runs_name_style == NULL || runs_name_link == NULL || runs_name_text == NULL)
            return -1;
    }
    vtp_set_aux_release(aux_decref);
    vtp_set_aux_retain(aux_incref);
    vtp_set_aux_share(aux_share_cache);
    /* With the GIL held around every call the engine's reference counts need no atomics. */
#ifdef Py_GIL_DISABLED
    vtp_set_atomic(1);
#else
    vtp_set_atomic(0);
#endif
    Py_INCREF(&EngineType);
    if (PyModule_AddObject(m, "Engine", (PyObject *)&EngineType) < 0)
        return -1;
    if (PyModule_AddIntConstant(m, "ABI", VTP_ABI_VERSION) < 0 ||
        PyModule_AddObject(m, "CLAIMED", PyLong_FromLongLong(ENGINE_CLAIMED)) < 0 ||
        PyModule_AddIntConstant(m, "COW", VTP_COW) < 0 ||
        PyModule_AddIntConstant(m, "COPY", VTP_COPY) < 0 ||
        PyModule_AddIntConstant(m, "OPT_CR_ON_LF", VTP_OPT_CR_ON_LF) < 0 ||
        PyModule_AddIntConstant(m, "OPT_PHANTOM_COLUMN", VTP_OPT_PHANTOM_COLUMN) < 0 ||
        PyModule_AddIntConstant(m, "OPT_KEEP_LAST", VTP_OPT_KEEP_LAST) < 0 ||
        PyModule_AddIntConstant(m, "OPT_NEGATIVE", VTP_OPT_NEGATIVE) < 0 ||
        PyModule_AddIntConstant(m, "OPT_REVERSE_WRAP", VTP_OPT_REVERSE_WRAP) < 0 ||
        PyModule_AddIntConstant(m, "OPT_TRACK_GRAPHICS", VTP_OPT_TRACK_GRAPHICS) < 0 ||
        PyModule_AddIntConstant(m, "OPT_AUDIT", VTP_OPT_AUDIT) < 0 ||
        PyModule_AddIntConstant(m, "OPT_NOWRAP", VTP_OPT_NOWRAP) < 0 ||
        PyModule_AddIntConstant(m, "OPT_ORIGIN", VTP_OPT_ORIGIN) < 0 ||
        PyModule_AddIntConstant(m, "OPT_TOP_HISTORY", VTP_OPT_TOP_HISTORY) < 0 ||
        PyModule_AddIntConstant(m, "OPT_PROTECT", VTP_OPT_PROTECT) < 0 ||
        PyModule_AddIntConstant(m, "TOKEN_MODE_BASE", VTP_TOKEN_MODE_BASE) < 0 ||
        PyModule_AddIntConstant(m, "OPT_SEVER_HISTORY", VTP_OPT_SEVER_HISTORY) < 0 ||
        PyModule_AddIntConstant(m, "STOP_TOKEN", VTP_STOP_TOKEN) < 0 ||
        PyModule_AddIntConstant(m, "STOP_DONE", VTP_DONE) < 0)
        return -1;
    return 0;
}

static PyModuleDef_Slot module_slots[] = {
    {Py_mod_exec, (void *)exec_module},
#ifdef Py_mod_multiple_interpreters
    {Py_mod_multiple_interpreters, Py_MOD_MULTIPLE_INTERPRETERS_NOT_SUPPORTED},
#endif
#ifdef Py_mod_gil
    {Py_mod_gil, Py_MOD_GIL_NOT_USED},
#endif
    {0, NULL},
};

static struct PyModuleDef module_def = {
    PyModuleDef_HEAD_INIT, "_vtengine", NULL, 0, module_methods, module_slots, NULL, NULL, NULL,
};

PyMODINIT_FUNC PyInit__vtengine(void) { return PyModuleDef_Init(&module_def); }
