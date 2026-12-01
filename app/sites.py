"""Static sites without a server: a member uploads a folder (as a .zip, or as a path→text map
from REST/MCP), the control plane checks and re-packs it, and the edge serves it from disk at
<name>.<base domain> (edge/warpyard-edge-agent.py `sync_sites`).

Everything a browser will be served passes through `normalize` here first, and the edge agent
re-checks every member name before it writes a byte as root — neither side trusts the other."""

import hashlib
import io
import re
import stat
import zipfile

from app.config import get_settings

# one path segment: no separators, no control characters, not "." / "..", nothing hidden
_SEG_RE = re.compile(r"^[A-Za-z0-9_@()+,=~!\[\] -][A-Za-z0-9._@()+,=~!\[\] -]{0,99}$")
_JUNK = ("__MACOSX/", ".DS_Store", "Thumbs.db")


class SiteError(ValueError):
    """The upload can't be published as it is; the message is safe to show the member."""


def _clean_path(name: str) -> str | None:
    """A safe relative path, or None for something to skip silently (folders, OS junk)."""
    name = name.replace("\\", "/")
    if name.endswith("/") or any(j in name for j in _JUNK):
        return None
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if not parts:
        return None
    if name.startswith("/") or any(p == ".." or not _SEG_RE.match(p) for p in parts) or len(parts) > 12:
        raise SiteError(f"'{name[:80]}' isn't a file name a site can use (plain names, no hidden files, no '..').")
    return "/".join(parts)


def _pack(files: dict[str, bytes]) -> tuple[bytes, str]:
    """A deterministic zip (sorted names, fixed timestamps) and its sha256 — the same content
    always has the same hash, so re-uploading an unchanged folder changes nothing on the edge."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name in sorted(files):
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            z.writestr(info, files[name])
    data = buf.getvalue()
    return data, hashlib.sha256(data).hexdigest()


def _finish(files: dict[str, bytes]) -> tuple[bytes, str, int, int]:
    s = get_settings()
    # a zipped folder usually carries the folder itself as the first path segment: drop it
    if files and "index.html" not in files:
        tops = {n.split("/", 1)[0] for n in files}
        if len(tops) == 1 and all("/" in n for n in files):
            files = {n.split("/", 1)[1]: d for n, d in files.items()}
    if "index.html" not in files:
        raise SiteError("The site needs an index.html at its top level.")
    if len(files) > s.SITE_MAX_FILES:
        raise SiteError(f"Too many files ({len(files)}); a site can hold {s.SITE_MAX_FILES}.")
    total = sum(len(d) for d in files.values())
    if total > s.SITE_MAX_BYTES:
        raise SiteError(
            f"The site is {total // 1_000_000} MB unpacked; the limit is {s.SITE_MAX_BYTES // 1_000_000} MB."
        )
    data, sha = _pack(files)
    return data, sha, total, len(files)


def normalize_zip(raw: bytes) -> tuple[bytes, str, int, int]:
    """(packed zip, sha256, unpacked bytes, file count) from an uploaded .zip."""
    s = get_settings()
    if len(raw) > s.SITE_MAX_BYTES:
        raise SiteError(f"The upload is too big; the limit is {s.SITE_MAX_BYTES // 1_000_000} MB.")
    try:
        z = zipfile.ZipFile(io.BytesIO(raw))
        infos = z.infolist()
    except (zipfile.BadZipFile, OSError, ValueError):
        raise SiteError("That isn't a .zip file. Zip the folder that holds index.html and upload that.") from None
    files: dict[str, bytes] = {}
    budget = s.SITE_MAX_BYTES
    for info in infos[: s.SITE_MAX_FILES * 4]:
        if stat.S_ISLNK(info.external_attr >> 16):
            raise SiteError("The zip contains a symbolic link; a site is plain files only.")
        if info.flag_bits & 0x1:
            raise SiteError("The zip is password-protected.")
        path = _clean_path(info.filename)
        if path is None:
            continue
        if info.file_size > budget:  # declared size: refuse before inflating anything huge
            raise SiteError(f"The site is over the {s.SITE_MAX_BYTES // 1_000_000} MB limit unpacked.")
        try:
            with z.open(info) as f:
                data = f.read(budget + 1)
        except (zipfile.BadZipFile, OSError, RuntimeError, NotImplementedError, ValueError):
            raise SiteError(f"'{path}' in the zip couldn't be read.") from None
        budget -= len(data)
        if budget < 0:
            raise SiteError(f"The site is over the {s.SITE_MAX_BYTES // 1_000_000} MB limit unpacked.")
        files[path] = data
    return _finish(files)


def normalize_files(files: dict) -> tuple[bytes, str, int, int]:
    """The same from a {path: text} map (REST JSON / MCP — how an AI publishes a small site)."""
    if not isinstance(files, dict) or not files:
        raise SiteError("Give the site's files as {path: content}, with at least index.html.")
    out: dict[str, bytes] = {}
    for name, content in files.items():
        if not isinstance(name, str) or not isinstance(content, str):
            raise SiteError("File names and contents must be text.")
        path = _clean_path(name)
        if path is None:
            raise SiteError(f"'{name[:80]}' isn't a file name a site can use.")
        out[path] = content.encode()
    return _finish(out)
