"""Optional Hatchling build hook to bundle the native engine into platform wheels."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
import sysconfig
import tempfile
import typing as t
from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface

_CFLAGS = ("-O3", "-fPIC", "-Wall", "-Wextra", "-Wpedantic", "-std=c11")


def _wheel_tag() -> str:
    """Return the CPython ABI and platform tag for the running interpreter."""
    version = sys.version_info
    python = f"cp{version.major}{version.minor}"
    abi = python + ("t" if sysconfig.get_config_var("Py_GIL_DISABLED") else "")
    platform = sysconfig.get_platform().replace("-", "_").replace(".", "_")
    return f"{python}-{abi}-{platform}"


def _compile_extension(root: Path, out: Path) -> tuple[Path, str]:
    """Compile the C engine and CPython shim into a single extension module."""
    src_env = os.environ.get("LIBVT_NATIVE_SRC")
    src = Path(src_env).resolve() if src_env else (root / "native" / "engine").resolve()
    cc = shlex.split(os.environ.get("CC", "gcc"))
    include = sysconfig.get_paths()["include"]
    ext_suffix = str(sysconfig.get_config_var("EXT_SUFFIX") or ".so")
    obj_path = out / "vtengine.o"
    so_path = out / f"_vtengine{ext_suffix}"

    subprocess.run(
        [*cc, *_CFLAGS, "-c", str(src / "vtengine.c"), "-o", str(obj_path)],
        check=True,
    )
    subprocess.run(
        [
            *cc,
            *_CFLAGS,
            "-Wno-pedantic",
            "-shared",
            str(src / "_vtengine.c"),
            str(obj_path),
            f"-I{include}",
            f"-I{src}",
            "-o",
            str(so_path),
        ],
        check=True,
    )
    return so_path, ext_suffix


class CustomBuildHook(BuildHookInterface):
    """Compile and attach ``libvt._vtengine`` when ``LIBVT_BUILD_NATIVE=1``."""

    _scratch: tempfile.TemporaryDirectory[str] | None = None

    def initialize(self, version: str, build_data: dict[str, t.Any]) -> None:
        """Build the optional native extension when building native wheels."""
        del version
        if os.environ.get("LIBVT_BUILD_NATIVE") != "1":
            return
        if sys.implementation.name != "cpython":
            msg = "Native wheel builds require CPython"
            raise RuntimeError(msg)
        self._scratch = tempfile.TemporaryDirectory(prefix="libvt-native-wheel-")
        so_path, ext_suffix = _compile_extension(
            Path(self.root), Path(self._scratch.name)
        )
        build_data["pure_python"] = False
        build_data["tag"] = _wheel_tag()
        build_data["force_include"][str(so_path)] = f"libvt/_vtengine{ext_suffix}"

    def finalize(
        self, version: str, build_data: dict[str, t.Any], artifact_path: str
    ) -> None:
        """Remove temporary compilation files after the wheel finishes."""
        del version, build_data, artifact_path
        if self._scratch is not None:
            self._scratch.cleanup()
            self._scratch = None
