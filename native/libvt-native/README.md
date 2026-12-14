# libvt-native

The optional packed-row engine for [libvt](https://libvt.git-pull.com) targets
CPython on little-endian Linux (x86-64 and AArch64). Each wheel matches the
interpreter ABI that built it, including the free-threaded ABI.

Install `libvt[native]` where a matching wheel is available. For a source
checkout, run `uv sync --frozen --extra native --reinstall-package libvt-native`
from the repository root. The build needs CPython headers, GCC or Clang with
C11 and GNU `__atomic_*` builtins, and an ELF loader that resolves `$ORIGIN`.
Set `CC=clang` to use Clang. The default is `gcc`.

The first `Terminal` construction checks the engine ABI and runs the admission
tests. `LIBVT_IMPLEMENTATION=auto` falls back to Python if either check fails.
`LIBVT_IMPLEMENTATION=python` skips loading the engine.
`LIBVT_IMPLEMENTATION=native` raises if the engine cannot load.
