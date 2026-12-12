#!/bin/bash
# Build libvtengine.so (plain C ABI) and the CPython shim against the selected interpreter.
# Usage: PYBIN=<python> build.sh <output-dir> [extra cflags...]
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
py=${PYBIN:?set PYBIN to the interpreter that will import the shim}
out=${1:?output directory}
shift
mkdir -p "$out"
inc=$("$py" -c "import sysconfig;print(sysconfig.get_paths()['include'])")
suffix=$("$py" -c "import sysconfig;print(sysconfig.get_config_var('EXT_SUFFIX'))")
cflags=(-O3 -fPIC -Wall -Wextra -Wpedantic -std=c11 "$@")
"${CC:-gcc}" "${cflags[@]}" -shared "$here/vtengine.c" -o "$out/libvtengine.so"
"${CC:-gcc}" "${cflags[@]}" -Wno-pedantic -shared "$here/_vtengine.c" -I"$inc" -I"$here" \
  -L"$out" -lvtengine -Wl,-rpath,'$ORIGIN' -o "$out/_vtengine$suffix"
