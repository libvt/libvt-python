"""Soft-wrap reflow engine for primary :class:`~libvt.screen.Screen` resizes."""

from __future__ import annotations

import collections.abc
import typing as t

from libvt._grid import (
    _PEN_BASE_MASK,
    FrozenRow,
    RowLike,
    _CellExt,
    _Row,
    raw_width_bits,
)
from libvt._ucd import WidthRole

if t.TYPE_CHECKING:
    from libvt.screen import Screen


def reflow_primary_screen(
    screen: Screen,
    *,
    rows: int,
    cols: int,
    extra_pins: collections.abc.Sequence[tuple[int, int]] = (),
) -> tuple[tuple[int, int], ...]:
    """Reflow soft-wrapped lines across scrollback and viewport on *screen*."""
    hist_rows = list(screen._history.freeze())
    hist_len = len(hist_rows)
    old_first_abs = screen._scrolled_total - hist_len

    last_active = screen._cur_row
    for r_idx in range(len(screen._rows) - 1, screen._cur_row, -1):
        if screen._rows[r_idx].used > 0 or screen._rows[r_idx].wrapped:
            last_active = r_idx
            break

    total = hist_len + last_active + 1
    cur_abs_idx = hist_len + screen._cur_row
    eff_cur_col = screen._cur_col + (1 if screen._pending_wrap else 0)

    gfx_roots = screen._gfx.root_placement_pins() if screen._gfx is not None else []
    n_extra = len(extra_pins)
    all_pins: list[tuple[int, int]] = list(extra_pins)
    for _, g_abs, g_col in gfx_roots:
        all_pins.append((g_abs, g_col))

    mapped_out: list[tuple[int, int] | None] = [None] * len(all_pins)
    pins_by_row: dict[int, list[tuple[int, int]]] = {}
    for p_idx, (p_abs, p_col) in enumerate(all_pins):
        rel_in = p_abs - old_first_abs
        if 0 <= rel_in < total:
            pins_by_row.setdefault(rel_in, []).append((p_idx, p_col))

    new_all: list[RowLike] = []
    new_cur_abs = 0
    new_cur_col = 0
    new_pending_wrap = False
    cursor_placed = False
    viewport_start = 0

    idx = 0
    while idx < total:
        if idx < hist_len:
            fr = hist_rows[idx]
            if not fr.wrapped:
                fr_t_cols = len(fr.cells) if fr.cells is not None else len(fr.text)
                fr_used = (
                    fr_t_cols
                    if (not fr.runs and not fr.exts)
                    else max(
                        fr_t_cols,
                        fr.runs[-1][0] if fr.runs else 0,
                        (fr.exts[-1][0] + 1) if fr.exts else 0,
                    )
                )
                if fr_used <= cols:
                    out_idx = len(new_all)
                    new_all.append(fr)
                    if pins_by_row:
                        row_ps = pins_by_row.get(idx)
                        if row_ps is not None:
                            for p_idx, p_col in row_ps:
                                mapped_out[p_idx] = (
                                    out_idx,
                                    min(cols - 1, max(0, p_col)),
                                )
                    idx += 1
                    continue

        group_start = idx
        if group_start == hist_len:
            viewport_start = len(new_all)
        while idx + 1 < total:
            cur_src = hist_rows[idx] if idx < hist_len else screen._rows[idx - hist_len]
            if not cur_src.wrapped:
                break
            idx += 1
        group_end = idx
        idx += 1

        if group_start <= cur_abs_idx < group_end:
            cur_r_src = (
                hist_rows[cur_abs_idx]
                if cur_abs_idx < hist_len
                else screen._rows[cur_abs_idx - hist_len]
            )
            cur_r_cols = cur_r_src.cols
            if eff_cur_col >= cur_r_cols:
                cur_abs_idx += 1
                eff_cur_col = 0

        cells: list[tuple[str, int, int, _CellExt | None, int]] = []
        cell_pins: dict[int, list[tuple[int, int]]] = {}
        carried_pins: list[int] = []
        after_group_pins: list[tuple[int, int]] = []
        cur_after_extra: int | None = None
        carry_cur = False

        for r_i in range(group_start, group_end + 1):
            src = hist_rows[r_i] if r_i < hist_len else screen._rows[r_i - hist_len]
            is_last = r_i == group_end
            src_cols = src.cols
            src_t_used = (
                src.text_used
                if isinstance(src, _Row)
                else (len(src.cells) if src.cells is not None else len(src.text))
            )
            row_limit = src_cols if not is_last else src_t_used
            if r_i == cur_abs_idx and eff_cur_col >= row_limit:
                cur_after_extra = eff_cur_col - row_limit

            row_ps = pins_by_row.get(r_i)
            col_pins_map: dict[int, list[int]] | None = None
            if row_ps is not None:
                col_pins_map = {}
                for p_idx, p_col in row_ps:
                    eff_pc = max(0, p_col)
                    if eff_pc >= row_limit:
                        if is_last:
                            after_group_pins.append((p_idx, eff_pc - row_limit))
                        else:
                            carried_pins.append(p_idx)
                    else:
                        col_pins_map.setdefault(eff_pc, []).append(p_idx)

            for c_i in range(row_limit):
                word = src.attr_at(c_i)
                rb = raw_width_bits(word)
                is_cur = r_i == cur_abs_idx and c_i == eff_cur_col
                here_pins = col_pins_map.get(c_i) if col_pins_map is not None else None
                if rb == int(WidthRole.SPACER_HEAD):
                    if is_cur:
                        carry_cur = True
                    if here_pins:
                        carried_pins.extend(here_pins)
                    continue
                if rb == int(WidthRole.SPACER_TAIL):
                    if is_cur and cells:
                        p_ch, p_w, p_cw, p_ext, _ = cells[-1]
                        cells[-1] = (p_ch, p_w, p_cw, p_ext, 1)
                    if here_pins:
                        if cells:
                            prev_k = len(cells) - 1
                            tgt = cell_pins.setdefault(prev_k, [])
                            for p_idx in here_pins:
                                tgt.append((p_idx, 1))
                        else:
                            carried_pins.extend(here_pins)
                    continue
                cw = 2 if rb == int(WidthRole.WIDE) else 1
                base_word = word & _PEN_BASE_MASK
                cur_off = 0 if (is_cur or carry_cur) else -1
                carry_cur = False
                cell_k = len(cells)
                if carried_pins or here_pins:
                    tgt = cell_pins.setdefault(cell_k, [])
                    for p_idx in carried_pins:
                        tgt.append((p_idx, 0))
                    carried_pins.clear()
                    if here_pins:
                        for p_idx in here_pins:
                            tgt.append((p_idx, 0))
                ch_val = src.char_at(c_i)
                cells.append(
                    (
                        ch_val,
                        base_word,
                        cw,
                        src.ext_at(c_i),
                        cur_off,
                    )
                )

        if not cells:
            empty_row = _Row(cols, gen_counter=screen._gen_counter)
            new_all.append(empty_row)
            out_idx = len(new_all) - 1
            if group_start <= cur_abs_idx <= group_end and not cursor_placed:
                extra = 0 if cur_after_extra is None else cur_after_extra
                new_cur_abs = out_idx
                new_cur_col = min(cols - 1, extra)
                new_pending_wrap = False
                cursor_placed = True
            for p_idx in carried_pins:
                mapped_out[p_idx] = (out_idx, 0)
            for p_idx, p_extra in after_group_pins:
                mapped_out[p_idx] = (out_idx, min(cols - 1, p_extra))
            continue

        cur_out = _Row(cols, gen_counter=screen._gen_counter)
        new_all.append(cur_out)
        out_col = 0
        for cell_k, (ch, base_w, cw, ce, cur_off) in enumerate(cells):
            eff_cw = cw
            eff_ch = ch
            if eff_cw == 2 and cols == 1:
                eff_ch = "\ufffd"
                eff_cw = 1

            if out_col + eff_cw > cols:
                if out_col < cols:
                    cur_out.write_spacer_head(out_col, 0, None)
                cur_out.wrapped = True
                cur_out = _Row(cols, gen_counter=screen._gen_counter)
                new_all.append(cur_out)
                out_col = 0

            out_idx = len(new_all) - 1
            if cur_off >= 0 and not cursor_placed:
                new_cur_abs = out_idx
                new_cur_col = min(cols - 1, out_col + cur_off)
                new_pending_wrap = False
                cursor_placed = True

            c_ps = cell_pins.get(cell_k)
            if c_ps is not None:
                for p_idx, p_off in c_ps:
                    mapped_out[p_idx] = (
                        out_idx,
                        min(cols - 1, out_col + p_off),
                    )

            if eff_cw == 2:
                cur_out.write_wide(out_col, eff_ch, base_w, ce)
                out_col += 2
            else:
                cur_out.write_narrow(out_col, eff_ch, base_w, ce)
                out_col += 1

        last_out_idx = len(new_all) - 1
        for p_idx in carried_pins:
            mapped_out[p_idx] = (last_out_idx, min(cols - 1, out_col))
        for p_idx, p_extra in after_group_pins:
            mapped_out[p_idx] = (
                last_out_idx,
                min(cols - 1, out_col + p_extra),
            )

        if (cur_after_extra is not None or carry_cur) and not cursor_placed:
            extra = 0 if cur_after_extra is None else cur_after_extra
            new_cur_abs = last_out_idx
            if extra == 0 and out_col == cols:
                new_cur_col = cols - 1
                new_pending_wrap = True
            else:
                new_cur_col = min(cols - 1, out_col + extra)
                new_pending_wrap = False
            cursor_placed = True

    if not new_all:
        new_all.append(_Row(cols, gen_counter=screen._gen_counter))

    last_in_abs = old_first_abs + total - 1
    last_out_base = len(new_all) - 1
    for p_idx, (p_abs, p_col) in enumerate(all_pins):
        if p_abs > last_in_abs:
            mapped_out[p_idx] = (
                last_out_base + (p_abs - last_in_abs),
                min(cols - 1, max(0, p_col)),
            )

    hist_cut = max(0, len(new_all) - rows)
    # Keep existing bottom padding from pulling hard history lines into view.
    if hist_cut < viewport_start:
        trailing_blanks = len(screen._rows) - last_active - 1
        hist_cut = min(viewport_start, hist_cut + trailing_blanks)
    hist_cut = min(hist_cut, new_cur_abs)

    prev_scrolled = screen._scrolled_total
    prev_evicted = screen._evicted_total
    evicted_in_reflow = screen._history.replace_all(new_all[:hist_cut])
    new_hist_len = len(screen._history)
    new_evicted = max(
        prev_evicted + evicted_in_reflow,
        prev_scrolled - new_hist_len,
    )
    screen._evicted_total = new_evicted
    screen._scrolled_total = new_evicted + new_hist_len

    viewport: list[_Row] = [
        (
            r_v.thaw(cols, gen_counter=screen._gen_counter)
            if isinstance(r_v, FrozenRow)
            else r_v
        )
        for r_v in new_all[hist_cut : hist_cut + rows]
    ]
    while len(viewport) < rows:
        viewport.append(_Row(cols, gen_counter=screen._gen_counter))
    for r_v in viewport:
        r_v.bind_counter(screen._gen_counter)
    screen._rows = viewport
    screen._cols = cols
    screen._cur_row = max(0, min(rows - 1, new_cur_abs - hist_cut))
    screen._cur_col = max(0, min(cols - 1, new_cur_col))
    screen._pending_wrap = new_pending_wrap

    if not all_pins:
        if screen._gfx is not None:
            screen._gfx.apply_reflow_pins(
                (),
                new_cols=cols,
                min_retained_abs_row=screen._evicted_total,
                max_abs=screen._scrolled_total + rows,
            )
        return ()

    final_pins: list[tuple[int, int]] = []
    new_first_abs = screen._scrolled_total - hist_cut
    for p_idx, (old_abs, old_col) in enumerate(all_pins):
        m_pair = mapped_out[p_idx]
        if m_pair is None:
            if old_abs < old_first_abs:
                mapped_abs = new_first_abs + (old_abs - old_first_abs)
            else:
                mapped_abs = old_abs
            final_pins.append((mapped_abs, min(cols - 1, max(0, old_col))))
        else:
            out_r, new_c = m_pair
            final_pins.append((new_first_abs + out_r, new_c))

    if screen._gfx is not None:
        remapped_gfx = [
            (gfx_idx, final_pins[n_extra + k][0], final_pins[n_extra + k][1])
            for k, (gfx_idx, _, _) in enumerate(gfx_roots)
        ]
        screen._gfx.apply_reflow_pins(
            remapped_gfx,
            new_cols=cols,
            min_retained_abs_row=screen._evicted_total,
            max_abs=screen._scrolled_total + rows,
        )

    return tuple(final_pins[:n_extra])


__all__ = ["reflow_primary_screen"]
