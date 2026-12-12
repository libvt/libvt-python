"""A zero-dependency PEP 517 backend for ``libvt-native``.

It compiles the engine and its CPython shim with the compiler on ``PATH`` (``CC``
overrides ``gcc``), exactly as ``native/engine/build.sh`` does, and writes a platform
wheel for the interpreter that runs it. Sources come from ``../engine`` or from
``LIBVT_NATIVE_SRC``. Staging happens in a temporary directory, so a build leaves
nothing in the source tree. Wheels carry local platform tags and are built locally;
only an ``auditwheel``-style repair would make one portable.
"""

from __future__ import annotations

import base64
import hashlib
import os
import subprocess
import sys
import sysconfig
import tempfile
import tomllib
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
PACKAGE = "libvt_native"
_CFLAGS = ["-O3", "-fPIC", "-Wall", "-Wextra", "-Wpedantic", "-std=c11"]
_EPOCH = (1980, 1, 1, 0, 0, 0)


def _project() -> dict[str, str]:
    data = tomllib.loads((HERE / "pyproject.toml").read_text(encoding="utf-8"))
    return data["project"]


def _tag() -> str:
    version = sys.version_info
    python = f"cp{version.major}{version.minor}"
    abi = python + ("t" if sysconfig.get_config_var("Py_GIL_DISABLED") else "")
    platform = sysconfig.get_platform().replace("-", "_").replace(".", "_")
    return f"{python}-{abi}-{platform}"


def _dist_info(project: dict[str, str]) -> tuple[str, str]:
    version = project["version"]
    return f"{PACKAGE}-{version}.dist-info", version


def _metadata(project: dict[str, str]) -> str:
    lines = [
        "Metadata-Version: 2.4",
        "Name: libvt-native",
        f"Version: {project['version']}",
        f"Summary: {project['description']}",
        f"Requires-Python: {project['requires-python']}",
        f"License-Expression: {project['license']}",
        "License-File: LICENSE",
    ]
    lines.extend(f"Classifier: {item}" for item in project.get("classifiers", ()))
    lines.append("Description-Content-Type: text/markdown")
    body = (HERE / "README.md").read_text(encoding="utf-8")
    return "\n".join(lines) + "\n\n" + body


def _source() -> Path:
    given = os.environ.get("LIBVT_NATIVE_SRC")
    return Path(given).resolve() if given else (HERE / ".." / "engine").resolve()


def _compile(out: Path) -> None:
    src = _source()
    cc = os.environ.get("CC", "gcc")
    include = sysconfig.get_paths()["include"]
    suffix = sysconfig.get_config_var("EXT_SUFFIX")
    run = subprocess.run
    run(
        [
            cc,
            *_CFLAGS,
            "-shared",
            str(src / "vtengine.c"),
            "-o",
            str(out / "libvtengine.so"),
        ],
        check=True,
    )
    run(
        [
            cc,
            *_CFLAGS,
            "-Wno-pedantic",
            "-shared",
            str(src / "_vtengine.c"),
            f"-I{include}",
            f"-I{src}",
            f"-L{out}",
            "-lvtengine",
            "-Wl,-rpath,$ORIGIN",
            "-o",
            str(out / f"_vtengine{suffix}"),
        ],
        check=True,
    )


def _record_line(name: str, data: bytes) -> str:
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=")
    return f"{name},sha256={digest.decode()},{len(data)}"


def get_requires_for_build_wheel(config_settings: object = None) -> list[str]:
    """Need nothing beyond the interpreter and a C compiler."""
    return []


def prepare_metadata_for_build_wheel(
    metadata_directory: str, config_settings: object = None
) -> str:
    """Write the dist-info directory for a wheel and return its name."""
    project = _project()
    info, _ = _dist_info(project)
    target = Path(metadata_directory) / info
    target.mkdir(parents=True, exist_ok=True)
    (target / "METADATA").write_text(_metadata(project), encoding="utf-8")
    return info


def build_wheel(
    wheel_directory: str,
    config_settings: object = None,
    metadata_directory: str | None = None,
) -> str:
    """Compile the engine and write the platform wheel; return its file name."""
    project = _project()
    info, version = _dist_info(project)
    tag = _tag()
    name = f"{PACKAGE}-{version}-{tag}.whl"
    files: dict[str, tuple[bytes, int]] = {}
    with tempfile.TemporaryDirectory(prefix="libvt-native-") as scratch:
        out = Path(scratch)
        _compile(out)
        for built in sorted(out.iterdir()):
            files[f"{PACKAGE}/{built.name}"] = (built.read_bytes(), 0o755)
    for source in sorted((HERE / "src" / PACKAGE).iterdir()):
        if source.is_file():
            files[f"{PACKAGE}/{source.name}"] = (source.read_bytes(), 0o644)
    files[f"{info}/METADATA"] = (_metadata(project).encode(), 0o644)
    files[f"{info}/WHEEL"] = (
        (
            "Wheel-Version: 1.0\nGenerator: libvt_native_build\n"
            f"Root-Is-Purelib: false\nTag: {tag}\n"
        ).encode(),
        0o644,
    )
    files[f"{info}/licenses/LICENSE"] = (
        (HERE.parents[1] / "LICENSE").read_bytes(),
        0o644,
    )
    record = [_record_line(path, data) for path, (data, _) in files.items()]
    record.append(f"{info}/RECORD,,")
    files[f"{info}/RECORD"] = (("\n".join(record) + "\n").encode(), 0o644)
    target = Path(wheel_directory) / name
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for path, (data, mode) in files.items():
            entry = zipfile.ZipInfo(path, _EPOCH)
            entry.external_attr = (0o100000 | mode) << 16
            entry.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(entry, data)
    return name
