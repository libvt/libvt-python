(topics-cli)=

# One-shot helpers and the CLI

Use {func}`~libvt.terminal.render` or {func}`~libvt.terminal.strip` to convert
a complete byte stream into text without keeping a stateful
{class}`~libvt.terminal.Terminal`. Use `python -m libvt` to inspect, render,
explain, or replay streams from a shell.

## `render()` vs `strip()`

- {func}`~libvt.terminal.render` emulates the full stream at `rows` × `cols` and
  returns the final viewport text (or `logical_text` with `unwrap=True`).
  Cursor moves, carriage returns, and erases overwrite earlier text.
- {func}`~libvt.terminal.strip` runs {class}`~libvt.parser.Parser` only,
  joining printable text plus horizontal tabs (`0x09`) and newlines (`0x0A`) in
  arrival order without applying cursor movement or terminal layout.

```{doctest}
>>> import libvt as vt
>>> raw = b"downloading...\r\x1b[K\x1b[32mdone\x1b[m"
>>> vt.render(raw, rows=1, cols=20)
'done'
>>> vt.strip(raw)
'downloading...done'
```

## Run `python -m libvt`

Pass a file path, or `-` / piped standard input, to any operation:

- `python -m libvt render [file|-] [--rows N] [--cols N] [--unwrap]` — print
  the final emulated viewport text.
- `python -m libvt strip [file|-]` — print printable text plus tabs and newlines
  in arrival order.
- `python -m libvt explain [file|-]` — list decoded control sequences, text
  runs, and byte offsets.
- `python -m libvt replay <file|-> [--to MARK] [--chunk-size N]` — reconstruct a
  saved `.vtr` failure recording (or version-one JSON failure artifact).

```console
$ printf 'old\r\033[Knew' | python -m libvt render --rows 1 --cols 20
new
```

```console
$ printf 'old\r\033[Knew' | python -m libvt strip
oldnew
```

```console
$ printf '\033[1;32mhi\033[0m\r\n' | python -m libvt explain
```

See {doc}`failure-replay` for saving `.vtr` recordings with `--vt-replay-dir`
and inspecting failures with `python -m libvt replay`.
