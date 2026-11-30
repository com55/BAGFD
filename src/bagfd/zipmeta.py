"""Member metadata stored beside a cached Japan ZIP pack.

``<pack>.meta.json`` records the size and CRC32 of every member of one pack. It
is written only after the pack matched its catalog hash, so later calls can
check just the extracted files they need instead of hashing the whole pack.

It is trusted only while the catalog still lists the same pack hash and the ZIP
is still present with the same size; otherwise it is ignored.
"""
from __future__ import annotations

import json
import logging
import os
import uuid
import zipfile
import zlib
from pathlib import Path

from .enums import VerifyMethod

logger = logging.getLogger(__name__)

META_SUFFIX = ".meta.json"
_VERSION = 1


def meta_path(zip_path: Path) -> Path:
    """Return where the metadata of ``zip_path`` is stored."""
    return zip_path.with_name(zip_path.name + META_SUFFIX)


def write_meta(zip_path: Path, hash_type: str, hash_value: str) -> None:
    """Record the members of a pack that has just matched its catalog hash.

    Reads only the ZIP's central directory. A failed write is logged, not
    raised: without metadata the pack is simply hash-checked again.
    """
    destination = meta_path(zip_path)
    temp = zip_path.parent / f".bagfd-{uuid.uuid4().hex}.part"
    try:
        with zipfile.ZipFile(zip_path) as zf:
            members = {
                info.filename: [info.file_size, info.CRC]
                for info in zf.infolist()
                if not info.is_dir()
            }
        record = {
            "version": _VERSION,
            "hash_type": hash_type.lower(),
            "hash_value": str(hash_value).lower(),
            "zip_size": zip_path.stat().st_size,
            "members": members,
        }
        temp.write_text(json.dumps(record, separators=(",", ":")), encoding="utf-8")
        os.replace(temp, destination)
    except (OSError, zipfile.BadZipFile) as exc:
        logger.warning("Could not write metadata for %s: %s", zip_path.name, exc)
    finally:
        temp.unlink(missing_ok=True)


def load_meta(
    zip_path: Path, hash_type: str, hash_value: str,
) -> dict[str, list[int]] | None:
    """Return ``{member: [size, crc32]}`` if the stored metadata can be trusted.

    Returns None when it is missing or unreadable, describes another pack
    version, or the ZIP is gone or no longer the recorded size.
    """
    try:
        record = json.loads(meta_path(zip_path).read_text(encoding="utf-8"))
        zip_size = zip_path.stat().st_size
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    expected = {
        "version": _VERSION,
        "hash_type": str(hash_type).lower(),
        "hash_value": str(hash_value).lower(),
        "zip_size": zip_size,
    }
    if any(record.get(key) != value for key, value in expected.items()):
        return None
    members = record.get("members")
    if not isinstance(members, dict) or not all(
        isinstance(entry, list)
        and len(entry) == 2
        and all(isinstance(number, int) for number in entry)
        for entry in members.values()
    ):
        return None
    return members


def discard_meta(zip_path: Path) -> None:
    """Delete the metadata of ``zip_path``, if any."""
    try:
        meta_path(zip_path).unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("Could not remove metadata for %s: %s", zip_path.name, exc)


def file_matches(path: Path, size: int, crc: int, verify: VerifyMethod) -> bool:
    """Check an extracted member against its recorded size and CRC32."""
    if not path.is_file():
        return False
    if verify == VerifyMethod.NONE:
        return True
    if path.stat().st_size != size:
        return False
    if verify == VerifyMethod.SIZE:
        return True
    actual = 0
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            actual = zlib.crc32(chunk, actual)
    return actual == crc
