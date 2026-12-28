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
 * styles use a cache lock or compare-and-swap so racing readers agree on one object.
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

/* ---- Python factories --------------------------------------------------------------------- */

/* This shim supports one interpreter. Publish its factories once, before the first engine
 * starts. Snapshots can outlive the terminal that selected the engine. */
typedef struct {
    PyObject *row_type, *run_type, *style_factory, *cell_factory, *compress;
} Bound;

static Bound *bound_state;
static inline const Bound *bound_get(void) { return __atomic_load_n(&bound_state, __ATOMIC_ACQUIRE); }

static PyObject *module_bind(PyObject *self, PyObject *args) {
    (void)self;
    PyObject *row, *run, *style, *cell, *compress;
    if (!PyArg_ParseTuple(args, "OOOOO", &row, &run, &style, &cell, &compress))
        return NULL;
    if (!PyType_Check(row) || !PyType_Check(run) || !PyCallable_Check(style) ||
        !PyCallable_Check(cell) || !PyCallable_Check(compress)) {
        PyErr_SetString(PyExc_TypeError, "bind expects row and run types plus style, cell and compression functions");
        return NULL;
    }
    static Bound factories;
#ifdef Py_GIL_DISABLED
    static PyMutex mutex;
    PyMutex_Lock(&mutex);
#endif
    const Bound *b = bound_get();
    if (b == NULL) {
        factories = (Bound){Py_NewRef(row), Py_NewRef(run), Py_NewRef(style),
                            Py_NewRef(cell), Py_NewRef(compress)};
        __atomic_store_n(&bound_state, &factories, __ATOMIC_RELEASE);
    }
#ifdef Py_GIL_DISABLED
    PyMutex_Unlock(&mutex);
#endif
    if (b != NULL && (b->row_type != row || b->run_type != run || b->style_factory != style ||
                      b->cell_factory != cell || b->compress != compress)) {
        PyErr_SetString(PyExc_RuntimeError, "native row factories already bound to different objects");
        return NULL;
    }
    Py_RETURN_NONE;
}

/* ---- styles and rows ---------------------------------------------------------------------- */

static uint64_t ctr_styles_py;

static PyObject *style_make(const vtp_style *s, PyObject *style_factory) {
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

/* Hold unpacked styles and object pins built before ENGINE_LOCK is acquired so zero Python
 * callbacks run while an engine mutex is held. */
typedef struct {
    vtp_style *items;
    Py_ssize_t len, cap;
} StyleVec;

static Py_ssize_t stylevec_push(StyleVec *vec, const vtp_style *s) {
    if (vec->len == vec->cap) {
        const Py_ssize_t next = vec->cap ? vec->cap * 2 : 16;
        if (next <= vec->cap || (size_t)next > SIZE_MAX / sizeof *vec->items) {
            PyErr_NoMemory();
            return -1;
        }
        vtp_style *grown = PyMem_Realloc(vec->items, (size_t)next * sizeof *vec->items);
        if (grown == NULL) {
            PyErr_NoMemory();
            return -1;
        }
        vec->items = grown;
        vec->cap = next;
    }
    vec->items[vec->len] = *s;
    return vec->len++;
}

static void stylevec_clear(StyleVec *vec) {
    PyMem_Free(vec->items);
    vec->items = NULL;
    vec->len = vec->cap = 0;
}

/* A host style key is (foreground, background, underline color, attributes). */
static int unpack_key(PyObject *key, vtp_style *s) {
    if (!PyTuple_Check(key)) {
        PyErr_Format(PyExc_TypeError, "expected tuple, got %.100s", Py_TYPE(key)->tp_name);
        return -1;
    }
    return PyArg_ParseTuple(key, "IIII", &s->fg, &s->bg, &s->underline_color, &s->attrs) ? 0 : -1;
}

static int intern_vec_slice(EngineObject *self, const StyleVec *vec, Py_ssize_t start,
                            Py_ssize_t count, uint32_t *out) {
    for (Py_ssize_t i = 0; i < count; i++) {
        const int32_t id = vtp_style_intern(self->engine, &vec->items[start + i]);
        if (id < 0)
            return -1;
        out[i] = (uint32_t)id;
    }
    return 0;
}

typedef struct {
    PyObject **items;
    Py_ssize_t len, cap;
} PinList;

static int pin_push(PinList *pins, PyObject *obj) {
    if (obj == NULL)
        return 0;
    if (pins->len == pins->cap) {
        const Py_ssize_t next = pins->cap ? pins->cap * 2 : 16;
        if (next <= pins->cap || (size_t)next > SIZE_MAX / sizeof *pins->items) {
            PyErr_NoMemory();
            return -1;
        }
        PyObject **grown = PyMem_Realloc(pins->items, (size_t)next * sizeof *pins->items);
        if (grown == NULL) {
            PyErr_NoMemory();
            return -1;
        }
        pins->items = grown;
        pins->cap = next;
    }
    Py_INCREF(obj);
    pins->items[pins->len++] = obj;
    return 0;
}

static void pin_clear(PinList *pins) {
    for (Py_ssize_t i = 0; i < pins->len; i++)
        Py_DECREF(pins->items[i]);
    PyMem_Free(pins->items);
    pins->items = NULL;
    pins->len = pins->cap = 0;
}

/* Snapshot every item reference of a type-checked list so concurrent threads or re-entrant
 * Python callbacks cannot shrink or reallocate ob_item mid-loop. */
static int snapshot_list(PyObject *obj, Py_ssize_t expected, Py_ssize_t *out_n, PyObject ***out,
                         const char *msg) {
    if (!PyList_Check(obj)) {
        PyErr_Format(PyExc_TypeError, "expected list, got %.100s", Py_TYPE(obj)->tp_name);
        return -1;
    }
    Py_ssize_t n = 0;
    PyObject **items = NULL;
    int bad_size = 0;
    int nomem = 0;
#if defined(Py_GIL_DISABLED) && PY_VERSION_HEX >= 0x030d0000
    Py_BEGIN_CRITICAL_SECTION(obj);
#endif
    n = PyList_GET_SIZE(obj);
    if (expected >= 0 && n != expected) {
        bad_size = 1;
    } else {
        items = PyMem_Calloc((size_t)n + 1, sizeof *items);
        if (items == NULL) {
            nomem = 1;
        } else {
            for (Py_ssize_t i = 0; i < n; i++) {
                items[i] = PyList_GET_ITEM(obj, i);
                Py_INCREF(items[i]);
            }
        }
    }
#if defined(Py_GIL_DISABLED) && PY_VERSION_HEX >= 0x030d0000
    Py_END_CRITICAL_SECTION();
#endif
    if (bad_size) {
        PyErr_SetString(PyExc_ValueError, msg);
        return -1;
    }
    if (nomem) {
        PyErr_NoMemory();
        return -1;
    }
    if (out_n != NULL)
        *out_n = n;
    *out = items;
    return 0;
}

static void free_snapshot(PyObject **items, Py_ssize_t n) {
    if (items == NULL)
        return;
    for (Py_ssize_t i = 0; i < n; i++)
        Py_XDECREF(items[i]);
    PyMem_Free(items);
}

static int u32_from_ulong(PyObject *obj, uint32_t *out, const char *what) {
    const unsigned long value = PyLong_AsUnsignedLong(obj);
    if (value == (unsigned long)-1 && PyErr_Occurred())
        return -1;
    if (value > UINT32_MAX) {
        PyErr_Format(PyExc_OverflowError, "%s exceeds 32-bit range", what);
        return -1;
    }
    *out = (uint32_t)value;
    return 0;
}

/* The engine's description of a Hyperlink: its object and the UTF-8 of its uri and id. The link
 * and string objects stay pinned until the caller finishes copying them into C storage. */
static int link_desc(PyObject *link, vtp_link_desc *out, PinList *pins) {
    PyObject *uri = PyObject_GetAttrString(link, "uri");
    PyObject *id = uri != NULL ? PyObject_GetAttrString(link, "id") : NULL;
    int status = -1;
    if (id != NULL && PyUnicode_Check(uri) && (id == Py_None || PyUnicode_Check(id))) {
        Py_ssize_t uri_len, id_len = 0;
        const char *uri_utf8 = PyUnicode_AsUTF8AndSize(uri, &uri_len);
        const char *id_utf8 = id == Py_None ? NULL : PyUnicode_AsUTF8AndSize(id, &id_len);
        if (uri_utf8 != NULL && (id == Py_None || id_utf8 != NULL)) {
            if (uri_len < 0 || id_len < 0 || (uint64_t)uri_len > UINT32_MAX ||
                (uint64_t)id_len > UINT32_MAX) {
                PyErr_SetString(PyExc_OverflowError, "link string exceeds 32-bit length");
            } else if (pin_push(pins, link) == 0 && pin_push(pins, uri) == 0 &&
                       (id == Py_None || pin_push(pins, id) == 0)) {
                out->object = link;
                out->uri = (const uint8_t *)uri_utf8;
                out->uri_len = (uint32_t)uri_len;
                out->id = (const uint8_t *)id_utf8;
                out->id_len = (uint32_t)id_len;
                status = 0;
            }
        }
    } else if (!PyErr_Occurred()) {
        PyErr_SetString(PyExc_TypeError, "a link needs a str uri and a str or None id");
    }
    Py_XDECREF(uri);
    Py_XDECREF(id);
    return status;
}

/* Parse one extension list without touching the engine; out[i].pen temporarily holds the index in
 * svec until the engine lock resolves it to a style id. */
static int parse_ext_row(PyObject *item, vtp_ext_cell **cells, uint32_t *count, StyleVec *svec,
                         PinList *pins) {
    *cells = NULL;
    *count = 0;
    if (item == Py_None)
        return 0;
    Py_ssize_t n = 0;
    PyObject **entries = NULL;
    if (snapshot_list(item, -1, &n, &entries, "invalid ext list") < 0)
        return -1;
    if (n == 0) {
        free_snapshot(entries, n);
        return 0;
    }
    if ((uint64_t)n > UINT32_MAX) {
        free_snapshot(entries, n);
        PyErr_SetString(PyExc_OverflowError, "extension row exceeds 32-bit count");
        return -1;
    }
    /* The cells, then one link description for each, in one block. */
    vtp_ext_cell *out = PyMem_Calloc((size_t)n, sizeof *out + sizeof(vtp_link_desc));
    if (out == NULL) {
        free_snapshot(entries, n);
        PyErr_NoMemory();
        return -1;
    }
    vtp_link_desc *descs = (vtp_link_desc *)(void *)(out + n);
    for (Py_ssize_t i = 0; i < n; i++) {
        PyObject *entry = entries[i];
        unsigned int col, role;
        PyObject *text, *key, *cell_object = Py_None, *link_object = Py_None;
        int written, protected_;
        long long origin;
        if (!PyTuple_Check(entry)) {
            PyErr_Format(PyExc_TypeError, "expected tuple, got %.100s", Py_TYPE(entry)->tp_name);
            PyMem_Free(out);
            free_snapshot(entries, n);
            return -1;
        }
        if (!PyArg_ParseTuple(entry, "IUIppLO|OO", &col, &text, &role, &written, &protected_, &origin,
                              &key, &cell_object, &link_object)) {
            PyMem_Free(out);
            free_snapshot(entries, n);
            return -1;
        }
        Py_ssize_t length;
        const char *utf8 = PyUnicode_AsUTF8AndSize(text, &length);
        vtp_style style_key;
        if (utf8 == NULL || unpack_key(key, &style_key) < 0) {
            PyMem_Free(out);
            free_snapshot(entries, n);
            return -1;
        }
        if (length < 0 || length > VTP_EXT_TEXT) {
            PyErr_SetString(PyExc_ValueError, "row");
            PyMem_Free(out);
            free_snapshot(entries, n);
            return -1;
        }
        const Py_ssize_t style_idx = stylevec_push(svec, &style_key);
        if (style_idx < 0 || (uint64_t)style_idx > UINT32_MAX || pin_push(pins, text) < 0 ||
            (cell_object != Py_None && pin_push(pins, cell_object) < 0)) {
            if (style_idx >= 0 && (uint64_t)style_idx > UINT32_MAX)
                PyErr_SetString(PyExc_OverflowError, "style count exceeds 32-bit range");
            PyMem_Free(out);
            free_snapshot(entries, n);
            return -1;
        }
        out[i].col = col;
        out[i].role = role;
        out[i].flags = (written ? 1u : 0u) | (protected_ ? 2u : 0u);
        out[i].pen = (uint32_t)style_idx;
        out[i].origin = origin;
        out[i].len = (uint32_t)length;
        out[i].text = (const uint8_t *)utf8;
        out[i].cell = cell_object == Py_None ? NULL : cell_object;
        if (link_object != Py_None) {
            if (link_desc(link_object, &descs[i], pins) < 0) {
                PyMem_Free(out);
                free_snapshot(entries, n);
                return -1;
            }
            out[i].link = &descs[i];
        }
    }
    free_snapshot(entries, n);
    *cells = out;
    *count = (uint32_t)n;
    return 0;
}

static int parse_palette_row(PyObject *palette, StyleVec *svec, uint32_t **out_remap,
                             Py_ssize_t *out_start, uint32_t *out_len) {
    *out_start = svec->len;
    *out_remap = NULL;
    *out_len = 0;
    if (palette == Py_None)
        return 0;
    if (!PyTuple_Check(palette)) {
        PyErr_Format(PyExc_TypeError, "expected tuple, got %.100s", Py_TYPE(palette)->tp_name);
        return -1;
    }
    const Py_ssize_t count = PyTuple_GET_SIZE(palette);
    if ((uint64_t)count > UINT32_MAX) {
        PyErr_SetString(PyExc_OverflowError, "palette exceeds 32-bit count");
        return -1;
    }
    uint32_t *map = PyMem_Calloc((size_t)count + 1, sizeof(uint32_t));
    if (map == NULL) {
        PyErr_NoMemory();
        return -1;
    }
    for (Py_ssize_t k = 0; k < count; k++) {
        vtp_style style_key;
        if (unpack_key(PyTuple_GET_ITEM(palette, k), &style_key) < 0 ||
            stylevec_push(svec, &style_key) < 0) {
            PyMem_Free(map);
            return -1;
        }
    }
    *out_remap = map;
    *out_len = (uint32_t)count;
    return 0;
}

static int resolve_row_styles(EngineObject *self, Py_ssize_t n, uint32_t *const *remap,
                              const Py_ssize_t *remap_start, const uint32_t *remap_len,
                              vtp_ext_cell *const *exts, const uint32_t *ext_counts,
                              const StyleVec *ext_svec, const StyleVec *pal_svec) {
    for (Py_ssize_t y = 0; y < n; y++) {
        if (remap[y] != NULL &&
            intern_vec_slice(self, pal_svec, remap_start[y], (Py_ssize_t)remap_len[y], remap[y]) <
                0)
            return -1;
        for (uint32_t i = 0; i < ext_counts[y]; i++) {
            const int32_t id = vtp_style_intern(self->engine, &ext_svec->items[exts[y][i].pen]);
            if (id < 0)
                return -1;
            exts[y][i].pen = (uint32_t)id;
        }
    }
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
    if (!need_engine(self)) {
        PyBuffer_Release(&tabs);
        return NULL;
    }
    PyObject *result = NULL;
    const uint32_t n = self->rows;
    if (tabs.len != (Py_ssize_t)self->cols) {
        PyErr_SetString(PyExc_ValueError, "load needs one entry per row and one tab flag per column");
        PyBuffer_Release(&tabs);
        return NULL;
    }
    vtp_limits limits = {0};
    unsigned long long osc, dcs, apc, hist_rows, hist_bytes, max_grapheme;
    unsigned int repeat, uni;
    unsigned int style_cap = 0;
    if (!PyTuple_Check(limits_tuple)) {
        PyErr_Format(PyExc_TypeError, "expected tuple, got %.100s", Py_TYPE(limits_tuple)->tp_name);
        PyBuffer_Release(&tabs);
        return NULL;
    }
    if (!PyArg_ParseTuple(limits_tuple, "KKKIKKKI|I", &osc, &dcs, &apc, &repeat, &hist_rows,
                          &hist_bytes, &max_grapheme, &uni, &style_cap)) {
        PyBuffer_Release(&tabs);
        return NULL;
    }
    limits.hist_rows = hist_rows;
    limits.hist_bytes = hist_bytes;
    limits.max_grapheme = max_grapheme;
    limits.uni = uni;
    limits.style_cap = style_cap;
    limits.max_osc = osc;
    limits.max_dcs = dcs;
    limits.max_apc = apc;
    limits.max_repeat = repeat;

    vtp_state st = {0};
    unsigned long long glyph, sequence, scrolled;
    int pending, last;
    if (!PyTuple_Check(state_tuple)) {
        PyErr_Format(PyExc_TypeError, "expected tuple, got %.100s", Py_TYPE(state_tuple)->tp_name);
        PyBuffer_Release(&tabs);
        return NULL;
    }
    if (!PyArg_ParseTuple(state_tuple, "IIpIIiKKKII", &st.y, &st.x, &pending, &st.anchor_row,
                          &st.anchor_col, &last, &glyph, &sequence, &scrolled, &st.top, &st.bottom)) {
        PyBuffer_Release(&tabs);
        return NULL;
    }
    if (st.y >= self->rows || st.x >= self->cols || st.bottom >= self->rows || st.top > st.bottom) {
        PyErr_SetString(PyExc_ValueError, "load failed (-2)");
        PyBuffer_Release(&tabs);
        return NULL;
    }
    vtp_style pen_style;
    if (unpack_key(pen_key, &pen_style) < 0) {
        PyBuffer_Release(&tabs);
        return NULL;
    }
    st.pending = (uint32_t)pending;
    st.last = last;
    st.glyph = glyph;
    st.sequence = sequence;
    st.scrolled = scrolled;

    const char *size_msg = "load needs one entry per row and one tab flag per column";
    PyObject **row_items = NULL, **wrapped_items = NULL, **identity_items = NULL;
    PyObject **aux_items = NULL, **palette_items = NULL, **ext_items = NULL, **charge_items = NULL;
    const uint8_t **rows = NULL;
    uint8_t *wrapped = NULL;
    uint64_t *identity = NULL;
    void **aux = NULL;
    Py_buffer *views = NULL;
    uint32_t **remap = NULL;
    Py_ssize_t *remap_start = NULL;
    uint32_t *remap_len = NULL;
    vtp_ext_cell **exts = NULL;
    uint32_t *ext_counts = NULL;
    uint32_t *charges = NULL;
    Py_ssize_t held = 0;
    PinList pins = {0};
    StyleVec ext_svec = {0}, pal_svec = {0};

    if (snapshot_list(row_list, n, NULL, &row_items, size_msg) < 0 ||
        snapshot_list(wrapped_list, n, NULL, &wrapped_items, size_msg) < 0 ||
        snapshot_list(identity_list, n, NULL, &identity_items, size_msg) < 0 ||
        snapshot_list(aux_list, n, NULL, &aux_items, size_msg) < 0 ||
        snapshot_list(palette_list, n, NULL, &palette_items, size_msg) < 0 ||
        snapshot_list(ext_list, n, NULL, &ext_items, "load needs one extension list and charge per row") < 0 ||
        snapshot_list(charge_list, n, NULL, &charge_items, "load needs one extension list and charge per row") < 0)
        goto release_lists;

    rows = PyMem_Calloc(n, sizeof *rows);
    wrapped = PyMem_Calloc(n, 1);
    identity = PyMem_Calloc(n, sizeof *identity);
    aux = PyMem_Calloc(n, sizeof *aux);
    views = PyMem_Calloc(n, sizeof *views);
    remap = PyMem_Calloc(n, sizeof *remap);
    remap_start = PyMem_Calloc(n, sizeof *remap_start);
    remap_len = PyMem_Calloc(n, sizeof *remap_len);
    exts = PyMem_Calloc(n, sizeof *exts);
    ext_counts = PyMem_Calloc(n, sizeof *ext_counts);
    charges = PyMem_Calloc(n, sizeof *charges);
    if (!rows || !wrapped || !identity || !aux || !views || !remap || !remap_start || !remap_len ||
        !exts || !ext_counts || !charges) {
        PyErr_NoMemory();
        goto release_lists;
    }

    for (uint32_t y = 0; y < n; y++) {
        if (PyObject_GetBuffer(row_items[y], &views[y], PyBUF_SIMPLE) < 0)
            goto release_lists;
        held++;
        if (views[y].len != (Py_ssize_t)self->cols * VTP_COLUMN) {
            PyErr_SetString(PyExc_ValueError, "row has the wrong byte length");
            goto release_lists;
        }
        rows[y] = views[y].buf;
        const int is_wrapped = PyObject_IsTrue(wrapped_items[y]);
        if (is_wrapped < 0)
            goto release_lists;
        wrapped[y] = (uint8_t)is_wrapped;
        identity[y] = PyLong_AsUnsignedLongLong(identity_items[y]);
        if (identity[y] == (uint64_t)-1 && PyErr_Occurred())
            goto release_lists;
        PyObject *item = aux_items[y];
        aux[y] = item == Py_None ? NULL : item;
        if (parse_palette_row(palette_items[y], &pal_svec, &remap[y], &remap_start[y], &remap_len[y]) < 0)
            goto release_lists;
        if (parse_ext_row(ext_items[y], &exts[y], &ext_counts[y], &ext_svec, &pins) < 0)
            goto release_lists;
        if (u32_from_ulong(charge_items[y], &charges[y], "charge") < 0)
            goto release_lists;
    }
    for (uint32_t y = 0; y < n; y++)
        if (aux[y] != NULL)
            Py_INCREF((PyObject *)aux[y]); /* the engine owns one reference per row */

    int status = VTP_OK;
    int style_full = 0, nomem = 0, styles_swapped = 0;
    ENGINE_LOCK(self);
    vtp_styles *old_styles = vtp_engine_styles(self->engine);
    if (old_styles != NULL)
        vtp_styles_retain(old_styles);
    vtp_styles_begin(self->engine);
    if (vtp_failed(self->engine)) {
        nomem = 1;
    } else {
        styles_swapped = 1;
        const int32_t pen_id = vtp_style_intern(self->engine, &pen_style);
        if (pen_id < 0 ||
            resolve_row_styles(self, n, remap, remap_start, remap_len, exts, ext_counts, &ext_svec,
                               &pal_svec) < 0) {
            style_full = 1;
        } else {
            st.pen = (uint32_t)pen_id;
            status = vtp_load(self->engine, &st, rows, wrapped, identity, aux,
                              (const uint32_t *const *)remap, remap_len,
                              (const vtp_ext_cell *const *)exts, ext_counts, charges, tabs.buf,
                              options, meta, &limits);
            if (status == VTP_OK) {
                styles_swapped = 0;
                self->drained = vtp_serial(self->engine);
                self->busy = self->claimed = 0;
            } else if (status != VTP_ERR_ROW && status != VTP_ERR_ARGUMENT &&
                       status != VTP_ERR_STYLE) {
                styles_swapped = 0;
            }
        }
    }
    if (styles_swapped && old_styles != NULL)
        vtp_styles_restore(self->engine, old_styles);
    if (old_styles != NULL)
        vtp_styles_release(old_styles);
    ENGINE_UNLOCK(self);

    if (nomem) {
        for (uint32_t y = 0; y < n; y++)
            if (aux[y] != NULL)
                Py_DECREF((PyObject *)aux[y]);
        PyErr_NoMemory();
    } else if (style_full) {
        for (uint32_t y = 0; y < n; y++)
            if (aux[y] != NULL)
                Py_DECREF((PyObject *)aux[y]);
        PyErr_SetString(PyExc_ValueError, "style table is full");
    } else if (status != VTP_OK) {
        if (status == VTP_ERR_ROW || status == VTP_ERR_ARGUMENT || status == VTP_ERR_STYLE) {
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
    } else {
        Py_INCREF(Py_None);
        result = Py_None;
    }
release_lists:
    pin_clear(&pins);
    stylevec_clear(&ext_svec);
    stylevec_clear(&pal_svec);
    for (Py_ssize_t y = 0; y < held; y++)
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
    PyBuffer_Release(&tabs);
    PyMem_Free(rows);
    PyMem_Free(wrapped);
    PyMem_Free(identity);
    PyMem_Free(aux);
    PyMem_Free(views);
    PyMem_Free(remap);
    PyMem_Free(remap_start);
    PyMem_Free(remap_len);
    free_snapshot(row_items, n);
    free_snapshot(wrapped_items, n);
    free_snapshot(identity_items, n);
    free_snapshot(aux_items, n);
    free_snapshot(palette_items, n);
    free_snapshot(ext_items, n);
    free_snapshot(charge_items, n);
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

static PyObject *seal_with(EngineObject *self, int force, int end_read) {
    if (!need_engine(self))
        return NULL;
    ENGINE_LOCK(self);
    const int sealed = force ? vtp_seal_force(self->engine) : vtp_seal(self->engine);
    if (end_read)
        self->busy = 0;
    ENGINE_UNLOCK(self);
    return PyBool_FromLong(sealed);
}

static PyObject *engine_seal(EngineObject *self, PyObject *Py_UNUSED(ignored)) {
    return seal_with(self, 0, 1);
}

static PyObject *engine_seal_force(EngineObject *self, PyObject *Py_UNUSED(ignored)) {
    return seal_with(self, 1, 1);
}

/* A synchronized update publishes inside a read. Keep the gate until the last byte. */
static PyObject *engine_seal_sync(EngineObject *self, PyObject *force) {
    return seal_with(self, force == Py_True, 0);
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
    if (valid && (!PyTuple_Check(key) ||
                  !PyArg_ParseTuple(key, "IIII", &s.fg, &s.bg, &s.underline_color, &s.attrs))) {
        if (!PyErr_Occurred())
            PyErr_Format(PyExc_TypeError, "expected tuple, got %.100s", Py_TYPE(key)->tp_name);
        return NULL;
    }
    vtp_link_desc desc = {0};
    PinList pins = {0};
    if (valid && link != Py_None && link_desc(link, &desc, &pins) < 0) {
        pin_clear(&pins);
        return NULL;
    }
    ENGINE_LOCK(self);
    vtp_saved_load(self->engine, valid, y, x, pending, wrap, &s,
                   valid && link != Py_None ? &desc : NULL, protect, origin);
    ENGINE_UNLOCK(self);
    pin_clear(&pins);
    Py_RETURN_NONE;
}

/* set_link(link): the current Hyperlink, or None. */
static PyObject *engine_set_link(EngineObject *self, PyObject *args) {
    PyObject *link;
    if (!PyArg_ParseTuple(args, "O", &link) || !need_engine(self))
        return NULL;
    vtp_link_desc desc = {0};
    PinList pins = {0};
    if (link != Py_None && link_desc(link, &desc, &pins) < 0) {
        pin_clear(&pins);
        return NULL;
    }
    ENGINE_LOCK(self);
    const int status = vtp_link_set(self->engine, link != Py_None ? &desc : NULL);
    ENGINE_UNLOCK(self);
    pin_clear(&pins);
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
    /* A Python row factory can let another thread run. Pin a consistent viewport before
     * calling it and never hold the engine mutex across a Python callback. */
    const uint32_t count = self->rows, cols = self->cols;
    vtp_row **rows = PyMem_Calloc(count, sizeof(*rows));
    if (rows == NULL)
        return PyErr_NoMemory();
    ENGINE_LOCK(self);
    vtp_styles *table = vtp_engine_styles(self->engine);
    vtp_styles_retain(table);
    for (uint32_t y = 0; y < count; y++) {
        rows[y] = vtp_view_row(self->engine, y);
        vtp_row_retain(rows[y]);
    }
    ENGINE_UNLOCK(self);
    PyObject *out = PyTuple_New(count);
    for (uint32_t y = 0; y < count; y++) {
        if (out != NULL) {
            PyObject *item = handle_row(rows[y], table, cols, 0);
            if (item == NULL)
                Py_CLEAR(out);
            else
                PyTuple_SET_ITEM(out, y, item);
        }
        vtp_row_release(rows[y]);
    }
    vtp_styles_release(table);
    PyMem_Free(rows);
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
    vtp_state published = {0};
    int pending;
    unsigned long long scrolled;
    if (!PyTuple_Check(state_tuple)) {
        PyErr_Format(PyExc_TypeError, "expected tuple, got %.100s", Py_TYPE(state_tuple)->tp_name);
        return NULL;
    }
    if (!PyArg_ParseTuple(state_tuple, "IIpK", &published.y, &published.x, &pending, &scrolled))
        return NULL;
    published.pending = (uint32_t)pending;
    published.scrolled = scrolled;

    const char *size_msg = "baseline needs one entry per changed row";
    Py_ssize_t n = 0;
    PyObject **y_items = NULL, **row_items = NULL, **wrapped_items = NULL, **identity_items = NULL;
    PyObject **palette_items = NULL, **charge_items = NULL, **ext_items = NULL;
    PyObject *result = NULL;
    uint32_t *ys = NULL;
    const uint8_t **rows = NULL;
    uint8_t *wrapped = NULL;
    uint64_t *identity = NULL;
    Py_buffer *views = NULL;
    uint32_t **remap = NULL;
    Py_ssize_t *remap_start = NULL;
    uint32_t *remap_len = NULL;
    uint32_t *charge = NULL;
    vtp_ext_cell **exts = NULL;
    uint32_t *ext_counts = NULL;
    Py_ssize_t held = 0;
    PinList pins = {0};
    StyleVec ext_svec = {0}, pal_svec = {0};

    if (snapshot_list(y_list, -1, &n, &y_items, size_msg) < 0 ||
        snapshot_list(row_list, n, NULL, &row_items, size_msg) < 0 ||
        snapshot_list(wrapped_list, n, NULL, &wrapped_items, size_msg) < 0 ||
        snapshot_list(identity_list, n, NULL, &identity_items, size_msg) < 0 ||
        snapshot_list(palette_list, n, NULL, &palette_items, size_msg) < 0 ||
        snapshot_list(charge_list, n, NULL, &charge_items, size_msg) < 0 ||
        snapshot_list(ext_list, n, NULL, &ext_items, size_msg) < 0)
        goto done;
    if ((uint64_t)n > UINT32_MAX) {
        PyErr_SetString(PyExc_OverflowError, "baseline row count exceeds 32-bit range");
        goto done;
    }

    ys = PyMem_Calloc((size_t)n + 1, sizeof *ys);
    rows = PyMem_Calloc((size_t)n + 1, sizeof *rows);
    wrapped = PyMem_Calloc((size_t)n + 1, 1);
    identity = PyMem_Calloc((size_t)n + 1, sizeof *identity);
    views = PyMem_Calloc((size_t)n + 1, sizeof *views);
    remap = PyMem_Calloc((size_t)n + 1, sizeof *remap);
    remap_start = PyMem_Calloc((size_t)n + 1, sizeof *remap_start);
    remap_len = PyMem_Calloc((size_t)n + 1, sizeof *remap_len);
    charge = PyMem_Calloc((size_t)n + 1, sizeof *charge);
    exts = PyMem_Calloc((size_t)n + 1, sizeof *exts);
    ext_counts = PyMem_Calloc((size_t)n + 1, sizeof *ext_counts);
    if (!ys || !rows || !wrapped || !identity || !views || !remap || !remap_start || !remap_len ||
        !charge || !exts || !ext_counts) {
        PyErr_NoMemory();
        goto done;
    }
    for (Py_ssize_t i = 0; i < n; i++) {
        if (u32_from_ulong(y_items[i], &ys[i], "row index") < 0)
            goto done;
        if (PyObject_GetBuffer(row_items[i], &views[i], PyBUF_SIMPLE) < 0)
            goto done;
        held++;
        if (views[i].len != (Py_ssize_t)self->cols * VTP_COLUMN) {
            PyErr_SetString(PyExc_ValueError, "row has the wrong byte length");
            goto done;
        }
        rows[i] = views[i].buf;
        const int is_wrapped = PyObject_IsTrue(wrapped_items[i]);
        if (is_wrapped < 0)
            goto done;
        wrapped[i] = (uint8_t)is_wrapped;
        identity[i] = PyLong_AsUnsignedLongLong(identity_items[i]);
        if (identity[i] == (uint64_t)-1 && PyErr_Occurred())
            goto done;
        if (u32_from_ulong(charge_items[i], &charge[i], "charge") < 0)
            goto done;
        if (parse_ext_row(ext_items[i], &exts[i], &ext_counts[i], &ext_svec, &pins) < 0)
            goto done;
        if (parse_palette_row(palette_items[i], &pal_svec, &remap[i], &remap_start[i], &remap_len[i]) < 0)
            goto done;
    }
    int status = VTP_OK;
    int style_full = 0;
    ENGINE_LOCK(self);
    if (resolve_row_styles(self, n, remap, remap_start, remap_len, exts, ext_counts, &ext_svec,
                           &pal_svec) < 0) {
        style_full = 1;
    } else {
        status = vtp_baseline(self->engine, (uint32_t)n, ys, rows, wrapped, identity,
                              (const uint32_t *const *)remap, remap_len,
                              (const vtp_ext_cell *const *)exts, ext_counts, charge, &published,
                              hist_same, meta_differs);
    }
    ENGINE_UNLOCK(self);
    if (style_full)
        PyErr_SetString(PyExc_ValueError, "style table is full");
    else if (status == VTP_ERR_ROW)
        PyErr_SetString(PyExc_ValueError, "row");
    else if (status == VTP_ERR_STYLE)
        PyErr_SetString(PyExc_ValueError, "style table is full");
    else if (status != VTP_OK)
        PyErr_Format(PyExc_ValueError, "baseline failed (%d)", status);
    else {
        Py_INCREF(Py_None);
        result = Py_None;
    }
done:
    pin_clear(&pins);
    stylevec_clear(&ext_svec);
    stylevec_clear(&pal_svec);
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
    PyMem_Free(remap_start);
    PyMem_Free(remap_len);
    PyMem_Free(charge);
    PyMem_Free(exts);
    PyMem_Free(ext_counts);
    free_snapshot(y_items, n);
    free_snapshot(row_items, n);
    free_snapshot(wrapped_items, n);
    free_snapshot(identity_items, n);
    free_snapshot(palette_items, n);
    free_snapshot(charge_items, n);
    free_snapshot(ext_items, n);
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
    const char *size_msg = "load_history needs one entry per row";
    Py_ssize_t n = 0;
    PyObject **row_items = NULL, **wrapped_items = NULL, **identity_items = NULL;
    PyObject **aux_items = NULL, **palette_items = NULL, **charge_items = NULL, **ext_items = NULL;
    PyObject *result = NULL;
    const uint8_t **rows = NULL;
    uint8_t *wrapped = NULL;
    uint64_t *identity = NULL;
    void **aux = NULL;
    Py_buffer *views = NULL;
    uint32_t **remap = NULL;
    Py_ssize_t *remap_start = NULL;
    uint32_t *remap_len = NULL;
    uint32_t *charge = NULL;
    vtp_ext_cell **exts = NULL;
    uint32_t *ext_counts = NULL;
    Py_ssize_t held = 0;
    PinList pins = {0};
    StyleVec ext_svec = {0}, pal_svec = {0};

    if (snapshot_list(row_list, -1, &n, &row_items, size_msg) < 0 ||
        snapshot_list(wrapped_list, n, NULL, &wrapped_items, size_msg) < 0 ||
        snapshot_list(identity_list, n, NULL, &identity_items, size_msg) < 0 ||
        snapshot_list(aux_list, n, NULL, &aux_items, size_msg) < 0 ||
        snapshot_list(palette_list, n, NULL, &palette_items, size_msg) < 0 ||
        snapshot_list(charge_list, n, NULL, &charge_items, size_msg) < 0 ||
        snapshot_list(ext_list, n, NULL, &ext_items, size_msg) < 0)
        goto done;
    if ((uint64_t)n > UINT32_MAX) {
        PyErr_SetString(PyExc_OverflowError, "history row count exceeds 32-bit range");
        goto done;
    }

    rows = PyMem_Calloc((size_t)n + 1, sizeof *rows);
    wrapped = PyMem_Calloc((size_t)n + 1, 1);
    identity = PyMem_Calloc((size_t)n + 1, sizeof *identity);
    aux = PyMem_Calloc((size_t)n + 1, sizeof *aux);
    views = PyMem_Calloc((size_t)n + 1, sizeof *views);
    remap = PyMem_Calloc((size_t)n + 1, sizeof *remap);
    remap_start = PyMem_Calloc((size_t)n + 1, sizeof *remap_start);
    remap_len = PyMem_Calloc((size_t)n + 1, sizeof *remap_len);
    charge = PyMem_Calloc((size_t)n + 1, sizeof *charge);
    exts = PyMem_Calloc((size_t)n + 1, sizeof *exts);
    ext_counts = PyMem_Calloc((size_t)n + 1, sizeof *ext_counts);
    if (!rows || !wrapped || !identity || !aux || !views || !remap || !remap_start || !remap_len ||
        !charge || !exts || !ext_counts) {
        PyErr_NoMemory();
        goto done;
    }
    for (Py_ssize_t y = 0; y < n; y++) {
        if (PyObject_GetBuffer(row_items[y], &views[y], PyBUF_SIMPLE) < 0)
            goto done;
        held++;
        if (views[y].len != (Py_ssize_t)self->cols * VTP_COLUMN) {
            PyErr_SetString(PyExc_ValueError, "row has the wrong byte length");
            goto done;
        }
        rows[y] = views[y].buf;
        const int is_wrapped = PyObject_IsTrue(wrapped_items[y]);
        if (is_wrapped < 0)
            goto done;
        wrapped[y] = (uint8_t)is_wrapped;
        identity[y] = PyLong_AsUnsignedLongLong(identity_items[y]);
        if (identity[y] == (uint64_t)-1 && PyErr_Occurred())
            goto done;
        PyObject *item = aux_items[y];
        aux[y] = item == Py_None ? NULL : item;
        if (u32_from_ulong(charge_items[y], &charge[y], "charge") < 0)
            goto done;
        if (parse_ext_row(ext_items[y], &exts[y], &ext_counts[y], &ext_svec, &pins) < 0)
            goto done;
        if (parse_palette_row(palette_items[y], &pal_svec, &remap[y], &remap_start[y], &remap_len[y]) < 0)
            goto done;
    }
    for (Py_ssize_t y = 0; y < n; y++)
        if (aux[y] != NULL)
            Py_INCREF((PyObject *)aux[y]);

    int status = VTP_OK;
    int style_full = 0;
    ENGINE_LOCK(self);
    if (resolve_row_styles(self, n, remap, remap_start, remap_len, exts, ext_counts, &ext_svec,
                           &pal_svec) < 0) {
        style_full = 1;
    } else {
        status = vtp_hist_load(self->engine, (uint32_t)n, rows, wrapped, identity, aux,
                               (const uint32_t *const *)remap, remap_len,
                               (const vtp_ext_cell *const *)exts, ext_counts, charge);
    }
    ENGINE_UNLOCK(self);

    if (style_full) {
        for (Py_ssize_t y = 0; y < n; y++)
            if (aux[y] != NULL)
                Py_DECREF((PyObject *)aux[y]);
        PyErr_SetString(PyExc_ValueError, "style table is full");
    } else if (status != VTP_OK) {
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
    } else {
        Py_INCREF(Py_None);
        result = Py_None;
    }
done:
    pin_clear(&pins);
    stylevec_clear(&ext_svec);
    stylevec_clear(&pal_svec);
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
    PyMem_Free(remap_start);
    PyMem_Free(remap_len);
    PyMem_Free(charge);
    if (exts != NULL)
        for (Py_ssize_t y = 0; y < n; y++)
            PyMem_Free(exts[y]);
    PyMem_Free(exts);
    PyMem_Free(ext_counts);
    free_snapshot(row_items, n);
    free_snapshot(wrapped_items, n);
    free_snapshot(identity_items, n);
    free_snapshot(aux_items, n);
    free_snapshot(palette_items, n);
    free_snapshot(charge_items, n);
    free_snapshot(ext_items, n);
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
    {"seal_sync", (PyCFunction)engine_seal_sync, METH_O, NULL},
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

static int runs_flush(PyObject *run_type, PyObject *out, Py_ssize_t start, Py_ssize_t stop,
                      const Py_UCS4 *text, Py_ssize_t length, PyObject *style, PyObject *link) {
    PyObject *s0 = PyLong_FromSsize_t(start), *s1 = PyLong_FromSsize_t(stop);
    PyObject *str = PyUnicode_FromKindAndData(PyUnicode_4BYTE_KIND, text, length);
    PyObject *run = NULL;
    if (s0 != NULL && s1 != NULL && str != NULL) {
        PyObject *args[5] = {s0, s1, str, style, link};
        run = PyObject_Vectorcall(run_type, args, 5, NULL);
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
            style = PyObject_GetAttrString(cell, "style");
            link = style != NULL ? PyObject_GetAttrString(cell, "hyperlink") : NULL;
            extra_text = link != NULL ? PyObject_GetAttrString(cell, "text") : NULL;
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
    result = PyList_AsTuple(out);
done:
    Py_XDECREF(first_style);
    Py_XDECREF(first_link);
    Py_XDECREF(out);
    PyMem_Free(text);
    return result;
}

/* ---- Lazy native row handles ---------------------------------------------------------------- */

/* A row returned by Snapshot.rows or the history views is a PackedRow whose columns stay in
 * engine memory. The handle holds one reference on the immutable native row and one on the style
 * table its pens index, so held frames stay valid after the engine moves on: the engine recycles a
 * row only when it holds the sole reference. Runs, text and the metrics project from that memory;
 * the packed bytes and the palette are built only by materialize(). The cache keeps a weak
 * reference to the Python row and a strong reference to its runs, which hold no row. */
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

/* Host rows can become compact history before the first read of their cache. */
static void cache_adopt_host_rows(CacheObject *c, vtp_row *row) {
    void *host = vtp_row_aux(row);
    if (host != NULL && !IS_CACHE(host)) {
        c->wref[0] = PyWeakref_NewRef((PyObject *)host, NULL);
        if (c->wref[0] == NULL)
            PyErr_Clear();
    }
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

/* Return a strong reference while the cache lock protects the weak reference. */
static PyObject *cache_row_locked(CacheObject *c, int form) {
    PyObject *w = c->wref[form];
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
    return row;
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

/* The constructor and compression check can both call Python. Keep the first live
 * wrapper installed for this form, including a concurrent first read of the other form
 * if the viewport and archive share one row. Consumes the reference to made. */
static PyObject *cache_publish_row(CacheObject *c, PyObject *made, int form, vtp_row *row,
                                   vtp_styles *table, uint32_t cols, const Bound *b) {
    PyObject *weak = PyWeakref_NewRef(made, NULL);
    if (weak == NULL) {
        Py_DECREF(made);
        return NULL;
    }
    PyObject *old = NULL;
    int shared = 0;
    CACHE_LOCK(c);
    PyObject *other = cache_row_locked(c, !form);
    if (other != NULL) {
        CACHE_UNLOCK(c);
        shared = row_form_is_shared(row, table, cols, b);
        if (shared < 0) {
            Py_DECREF(weak);
            Py_DECREF(made);
            Py_DECREF(other);
            return NULL;
        }
        CACHE_LOCK(c);
    }
    PyObject *winner = cache_row_locked(c, form);
    if (winner == NULL) {
        old = c->wref[form];
        c->wref[form] = Py_NewRef(shared ? c->wref[!form] : weak);
        winner = Py_NewRef(shared ? other : made);
    }
    CACHE_UNLOCK(c);
    Py_XDECREF(old);
    Py_XDECREF(other);
    Py_DECREF(weak);
    Py_DECREF(made);
    return winner;
}

static PyObject *handle_row(vtp_row *row, vtp_styles *table, uint32_t cols, int archived) {
    const Bound *b = bound_get();
    if (b == NULL) {
        PyErr_SetString(PyExc_RuntimeError, "row handles are not bound");
        return NULL;
    }
    /* A row loaded from Python keeps its original host object. */
    PyObject *known = (PyObject *)(archived ? vtp_row_aux2(row) : vtp_row_aux(row));
    if (known != NULL && !IS_CACHE(known))
        return Py_NewRef(known);
    CacheObject *cache = cache_acquire(row);
    const int form = archived != 0;
    if (cache != NULL) {
        CACHE_LOCK(cache);
        PyObject *again = cache_row_locked(cache, form);
        CACHE_UNLOCK(cache);
        if (again != NULL)
            return again;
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
    PyObject *made = PyObject_CallMethod(b->row_type, "_from_native", "OOO", (PyObject *)h,
                                         wrapped, identity);
    Py_DECREF(identity);
    Py_DECREF(h);
    if (made != NULL && cache != NULL)
        return cache_publish_row(cache, made, form, row, table, cols, b);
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
        0ULL, "styles_py",
        (unsigned long long)__atomic_load_n(&ctr_styles_py, __ATOMIC_RELAXED));
    if (reset) {
        __atomic_store_n(&ctr_made, 0, __ATOMIC_RELAXED);
        __atomic_store_n(&ctr_materialized, 0, __ATOMIC_RELAXED);
        __atomic_store_n(&ctr_runs, 0, __ATOMIC_RELAXED);
        __atomic_store_n(&ctr_runs_hit, 0, __ATOMIC_RELAXED);
        __atomic_store_n(&ctr_text, 0, __ATOMIC_RELAXED);
        __atomic_store_n(&ctr_ext_runs, 0, __ATOMIC_RELAXED);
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
    const Bound *b = bound_get();
    if (b == NULL) {
        PyErr_SetString(PyExc_RuntimeError, "row handles are not bound");
        return NULL;
    }
    return style_make(&st, b->style_factory);
}

static PyMethodDef module_methods[] = {
    {"make_style", module_make_style, METH_VARARGS, "Call the bound style factory on an engine style."},
    {"bind", module_bind, METH_VARARGS, "Register the Python factories for lazy native rows."},
    {"handle_counters", module_handle_counters, METH_VARARGS, "Executed row-handle counters."},
    {"global_counters", module_global_counters, METH_VARARGS, "Process-wide engine counters."},
    {"abi_version", module_abi, METH_NOARGS, "ABI version reported by the loaded libvtengine."},
    {"set_unicode", module_set_unicode, METH_VARARGS, "Install libvt's Unicode property tables."},
    {NULL, NULL, 0, NULL},
};

#if PY_VERSION_HEX >= 0x030d0000
static PyMutex init_mutex;
#endif
static int types_ready;

/* All loads of this shim share static types and the core's ownership callbacks.
 * Install both before the first engine can run and leave them alone afterwards. */
static int ready_types(void) {
    int status = 0;
#if PY_VERSION_HEX >= 0x030d0000
    PyMutex_Lock(&init_mutex);
#endif
    if (!types_ready) {
        if (PyType_Ready(&EngineType) < 0 || PyType_Ready(&SnapType) < 0 ||
            PyType_Ready(&HistType) < 0 || PyType_Ready(&HandleType) < 0 || PyType_Ready(&CacheType) < 0)
            status = -1;
        else {
            vtp_set_aux_release(aux_decref);
            vtp_set_aux_retain(aux_incref);
            vtp_set_aux_share(aux_share_cache);
#ifndef Py_GIL_DISABLED
            /* The GIL serializes calls to the core on a regular CPython build. */
            vtp_set_atomic(0);
#endif
            types_ready = 1;
        }
    }
#if PY_VERSION_HEX >= 0x030d0000
    PyMutex_Unlock(&init_mutex);
#endif
    return status;
}

static int exec_module(PyObject *m) {
    if (ready_types() < 0)
        return -1;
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
        PyModule_AddIntConstant(m, "OPT_ERASE_TO_HISTORY", VTP_OPT_ERASE_TO_HISTORY) < 0 ||
        PyModule_AddIntConstant(m, "OPT_NO_HPR_VPR", VTP_OPT_NO_HPR_VPR) < 0 ||
        PyModule_AddIntConstant(m, "OPT_REP_NO_WRAP", VTP_OPT_REP_NO_WRAP) < 0 ||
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
