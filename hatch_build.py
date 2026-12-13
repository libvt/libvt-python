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

_BASE_FLAGS = ("-O3", "-Wall", "-Wextra", "-std=c11")


def _wheel_tag() -> str:
    """Return the CPython ABI and platform tag for the running interpreter."""
    version = sys.version_info
    python = f"cp{version.major}{version.minor}"
    abi = python + ("t" if sysconfig.get_config_var("Py_GIL_DISABLED") else "")
    host = os.environ.get("_PYTHON_HOST_PLATFORM") or sysconfig.get_platform()
    platform = host.replace("-", "_").replace(".", "_")
    return f"{python}-{abi}-{platform}"


def _python_import_lib() -> Path:
    """Locate CPython's Windows import library for linking native extensions."""
    version = sys.version_info
    suffix = "t" if sysconfig.get_config_var("Py_GIL_DISABLED") else ""
    name = f"python{version.major}{version.minor}{suffix}.lib"
    for root in (sys.base_prefix, sys.prefix):
        candidate = Path(root) / "libs" / name
        if candidate.is_file():
            return candidate
    msg = f"CPython Windows import library not found: {name}"
    raise FileNotFoundError(msg)


def _compile_extension(root: Path, out: Path) -> tuple[Path, str]:
    """Compile the C engine and CPython shim into a single extension module."""
    src_env = os.environ.get("LIBVT_NATIVE_SRC")
    src = Path(src_env).resolve() if src_env else (root / "native" / "engine").resolve()
    include = sysconfig.get_paths()["include"]
    ext_suffix = str(sysconfig.get_config_var("EXT_SUFFIX") or ".so")
    so_path = out / f"_vtengine{ext_suffix}"

    if sys.platform == "win32":
        python_lib = _python_import_lib()
        gil_flags = (
            ("-DPy_GIL_DISABLED=1",)
            if sysconfig.get_config_var("Py_GIL_DISABLED")
            else ()
        )
        cc = shlex.split(os.environ.get("CC", "clang"))
        flags = (
            *_BASE_FLAGS,
            "-D_CRT_SECURE_NO_WARNINGS",
            "-D_WIN32_WINNT=0x0601",
            *gil_flags,
        )
        obj_path = out / "vtengine.obj"
        extra_compile: list[str] = []
        extra_link = ["-shared", f"-L{python_lib.parent}", str(python_lib)]
    elif sys.platform == "darwin":
        cc = shlex.split(os.environ.get("CC", "clang"))
        archflags = shlex.split(os.environ.get("ARCHFLAGS", ""))
        flags = (*_BASE_FLAGS, "-fPIC", *archflags)
        obj_path = out / "vtengine.o"
        extra_compile = []
        extra_link = ["-bundle", "-undefined", "dynamic_lookup"]
    else:
        cc = shlex.split(os.environ.get("CC", "gcc"))
        flags = (*_BASE_FLAGS, "-fPIC")
        obj_path = out / "vtengine.o"
        extra_compile = []
        extra_link = ["-shared"]

    subprocess.run(
        [
            *cc,
            *flags,
            *extra_compile,
            "-Wpedantic",
            "-c",
            str(src / "vtengine.c"),
            "-o",
            str(obj_path),
        ],
        check=True,
    )
    subprocess.run(
        [
            *cc,
            *flags,
            "-Wno-pedantic",
            *extra_link,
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
