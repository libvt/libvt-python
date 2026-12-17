"""Reported directories retain the peer's authority and path spelling."""

from __future__ import annotations

import pathlib
import re
import typing as t
import urllib.parse
from collections import abc
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ReportedDirectory:
    """A reported directory retaining the peer's wire spelling and authority."""

    family: str
    raw: bytes
    spelling: str
    authority: str | None = None


_DRIVE = re.compile(r"^[A-Za-z]:")
_UNC = re.compile(r"^[\\/]{2}([^\\/]*)(?:[\\/]([^\\/]*))?")
_SHELL_ESCAPE = re.compile(rb"\\\\|\\[xX]([0-9a-fA-F]{2})")


def _shell_bytes(raw: bytes) -> bytes:
    return _SHELL_ESCAPE.sub(lambda m: bytes([int(m[1], 16)]) if m[1] else b"\\", raw)


def _uri(path: str) -> urllib.parse.SplitResult | None:
    try:
        return urllib.parse.urlsplit(path)
    except ValueError:
        return None


def reported(
    data: bytes, family: str = "OSC 7", *, spelling: str | None = None
) -> ReportedDirectory:
    """Retain the wire payload even when its authority cannot be parsed."""
    text = data.decode("utf-8", "replace") if spelling is None else spelling
    unc = _UNC.match(text)
    uri = _uri(text)
    authority = unc[1] if unc else uri.netloc if uri and uri.scheme == "file" else None
    return ReportedDirectory(family, data, text, authority or None)


def _project_directory(
    path: str,
    flavor: t.Literal["posix", "windows"],
    authorities: abc.Collection[str],
) -> pathlib.PurePath | None:
    if not path or "\0" in path:
        return None
    unc = _UNC.match(path)
    if unc:
        server, share = unc.groups()
        if not server or not share or server not in authorities:
            return None
        if flavor == "posix" and "\\" in path:
            return None
    if flavor == "windows":
        return pathlib.PureWindowsPath(path)
    if _DRIVE.match(path):
        return None
    return pathlib.PurePosixPath(path)


def directory_path(
    report: ReportedDirectory,
    *,
    flavor: t.Literal["posix", "windows"],
    authorities: abc.Collection[str],
    encoding: str = "utf-8",
) -> pathlib.PurePath | None:
    """Interpret a trusted peer's spelling without contacting its filesystem."""
    if flavor not in ("posix", "windows"):
        msg = "unknown path flavor"
        raise ValueError(msg)
    if isinstance(authorities, str):
        authorities = (authorities,)
    if report.authority and report.authority not in authorities:
        return None
    raw = _shell_bytes(report.raw) if report.family == "OSC 633" else report.raw
    path = report.spelling
    # Recover the original bytes when the stored spelling came from the wire.
    if path == raw.decode("utf-8", "replace"):
        try:
            path = raw.decode(encoding)
        except UnicodeError:
            return None
    if not path or "\0" in path:
        return None
    if _DRIVE.match(path) or _UNC.match(path):
        return _project_directory(path, flavor, authorities)
    uri = _uri(path)
    if uri is None or uri.scheme not in ("", "file"):
        return None
    if not uri.scheme:
        return _project_directory(path, flavor, authorities)
    if (
        not uri.path
        or uri.query
        or uri.fragment
        or (uri.netloc and uri.netloc not in authorities)
        or re.search(r"%(?![0-9a-fA-F]{2})", uri.path)
    ):
        return None
    try:
        path = urllib.parse.unquote_to_bytes(uri.path.encode(encoding)).decode(encoding)
    except UnicodeError:
        return None
    if uri.netloc and uri.netloc.casefold() != "localhost":
        if flavor == "windows":
            share = path.lstrip("/\\")
            if _DRIVE.match(share):
                return None
            path = f"//{uri.netloc}/{share}"
        else:
            path = "/" + path.lstrip("/")
    elif flavor == "windows" and path.startswith("/") and _DRIVE.match(path[1:]):
        path = path[1:]
    return _project_directory(path, flavor, authorities)


__all__ = ["ReportedDirectory", "directory_path", "reported"]
