# libvt-native

The optional packed-row engine for [libvt](https://libvt.git-pull.com) accelerates
byte ingestion with automatic pure-Python fallback. CPython release platform
wheels bundle `libvt._vtengine` directly without an extra on Linux (`x86_64`,
`aarch64`), macOS (`arm64`, `x86_64`), and Windows (`AMD64`, `ARM64`), matching
the interpreter ABI that built the wheel (including free-threaded CPython);
PyPy and `py3-none-any` wheels use the pure-Python core.

From a source checkout, run `pip install -e native/libvt-native` or build the
extension in place with `LIBVT_BUILD_NATIVE=1 uv build --wheel`. Building
from source requires CPython headers and a C11 compiler with atomic builtins:
GCC (`CC=gcc`) or Clang (`CC=clang`) on POSIX (with an ELF `$ORIGIN` loader on
Linux) or Clang (`clang`) on Windows.

The first `Terminal` construction checks the engine ABI and runs the admission
tests. `LIBVT_IMPLEMENTATION=auto` falls back to Python if either check fails.
`LIBVT_IMPLEMENTATION=python` skips loading the engine.
`LIBVT_IMPLEMENTATION=native` raises if the engine cannot load.
