"""Per-user holding area for Cloud Sync uploads no ROM owns yet.

RetroArch never marks a refused file synced, so it retries every one on each
launch and holds content loading until the sync ends. With
`SYNC_RETROARCH_HOLD_UNMATCHED` on, such an upload is stored opaquely under the
client's exact path, listed in the manifest and served back, like a blob. Once
a ROM it names appears, the next manifest fetch adopts it into the ROM's own
storage.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from collections import defaultdict
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from functools import partial
from pathlib import Path

from fastapi import UploadFile
from sqlalchemy import func, select

from handler.database.base_handler import sync_session
from handler.filesystem import fs_asset_handler, fs_retroarch_sync_handler
from handler.filesystem.retroarch_sync_handler import BlobFile
from handler.redis_handler import async_cache
from handler.sync.retroarch import sync_handler
from handler.sync.retroarch.emulator_names import core_platforms
from handler.sync.retroarch.sync_handler import (
    ASSET_ROOTS,
    AssetKind,
    RetroArchBackupPath,
    RetroArchSyncPath,
)
from models.rom import Rom, RomFile
from models.user import User
from utils.filesystem import check_filename_length

HELD_CATEGORY = "held"
CONFLICTS_CATEGORY = "held-conflicts"

# Deep enough for a core's own subfolders (`saves/Beetle PSX HW/Beetle PSX HW/...`).
MAX_SEGMENTS = 8

# Looking held names up costs seconds on a large library, so adoption is tried
# again only once the library or the held files change, or this long after.
ADOPTION_RETRY_SECONDS = 60 * 60 * 24

# Walking the held tree costs a round trip per file and folder, seconds on a
# busy network share, and a manifest reads it several times. Every write to it
# goes through this module and moves the user's listing generation on, so a
# cached listing is never read stale; the expiry covers a change made by hand.
LISTING_SECONDS = 60 * 60

# sync_handler's backup pattern, for held paths its parser turns away.
_BACKUP_PATH = re.compile(r"deleted/(.+)-([0-9]{6}-[0-9]{6})")


def client_path(path: str) -> str | None:
    """`path` normalised, if it is one a held upload may live at: under `saves/` or `states/`."""
    segments = sync_handler.split_segments(path)
    if segments is None or not 2 <= len(segments) <= MAX_SEGMENTS:
        return None
    if segments[0] not in ASSET_ROOTS:
        return None
    try:
        for segment in segments:
            check_filename_length(segment)
    except ValueError:
        return None
    return "/".join(segments)


def disk_path(user: User, path: str) -> str:
    """Where the held copy of a normalised client path lives, under the assets root."""
    return sync_handler.user_blob_path(user, f"{HELD_CATEGORY}/{path}")


def held_file(user: User, path: str) -> Path | None:
    """The held file at a client path, if there is one."""
    held = client_path(path)
    if held is None:
        return None
    try:
        file = fs_retroarch_sync_handler.validate_path(disk_path(user, held))
    except ValueError:
        return None
    return file if file.is_file() else None


async def store(user: User, path: str, body: UploadFile) -> bool | None:
    """Hold an upload at its client path.

    Returns:
        Whether a held file was replaced, or None if the path cannot be held.
    """
    held = client_path(path)
    if held is None:
        return None
    target = disk_path(user, held)
    try:
        existed = await fs_retroarch_sync_handler.file_exists(target)
        await body.seek(0)
        await fs_retroarch_sync_handler.write_file(
            file=body, path=os.path.dirname(target), filename=os.path.basename(target)
        )
    except ValueError, OSError:
        return None
    finally:
        await _forget_listing(user)
    return existed


async def remove(user: User, path: str) -> bool:
    """Drop the held file at a client path, returning whether there was one."""
    held = client_path(path)
    if held is None:
        return False
    try:
        await fs_retroarch_sync_handler.remove_file(disk_path(user, held))
    except FileNotFoundError, ValueError:
        return False
    finally:
        await _forget_listing(user)
    return True


async def park(user: User, path: str) -> str:
    """Move a held file aside, out of the manifest, where nothing prunes it.

    Returns:
        Where it went, relative to the assets root.
    """
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
    target = sync_handler.user_blob_path(user, f"{CONFLICTS_CATEGORY}/{stamp}/{path}")
    try:
        await fs_retroarch_sync_handler.move_file_or_folder(
            disk_path(user, path), target
        )
    finally:
        await _forget_listing(user)
    return target


@asynccontextmanager
async def open_body(file: Path) -> AsyncIterator[UploadFile]:
    """A held file as an upload body."""
    with file.open("rb") as handle:
        yield UploadFile(handle, filename=file.name)


def _generation_key(user: User) -> str:
    return f"romm:retroarch_sync:held_generation:{user.id}"


async def _forget_listing(user: User) -> None:
    await async_cache.incr(_generation_key(user))


async def held_blobs(user: User) -> list[tuple[AssetKind, BlobFile]]:
    """Every held file, by the asset root it is under, from cache when nothing changed."""
    generation = await async_cache.get(_generation_key(user))
    if isinstance(generation, bytes):
        generation = generation.decode()
    # The assets root is in the key: user ids repeat across databases.
    root_path = fs_retroarch_sync_handler.base_path
    key = f"romm:retroarch_sync:held_listing:{root_path}:{user.id}:{generation or 0}"
    if (cached := await async_cache.get(key)) is not None:
        return [(root, BlobFile(*fields)) for root, *fields in json.loads(cached)]

    blobs = [
        (root, blob)
        for root in ASSET_ROOTS
        for blob in await fs_retroarch_sync_handler.list_blob_files(
            disk_path(user, root)
        )
    ]
    # A write since `generation` was read files this under a key no one reads.
    await async_cache.set(
        key,
        json.dumps(
            [(root, blob.relative_path, blob.size, blob.mtime) for root, blob in blobs]
        ),
        ex=LISTING_SECONDS,
    )
    return blobs


async def held_paths(user: User) -> list[str]:
    """Every held client path, sorted."""
    return sorted(
        f"{root}/{blob.relative_path}" for root, blob in await held_blobs(user)
    )


async def _md5(path: str) -> str | None:
    try:
        return await fs_retroarch_sync_handler.compute_file_md5(path)
    except ValueError, OSError:
        return None


async def with_held_entries(
    user: User, manifest: list[dict[str, str]]
) -> list[dict[str, str]]:
    """`manifest` plus every held file no stored asset already lists at its path."""
    listed = {entry["path"] for entry in manifest}
    paths: list[str] = []
    jobs = []
    for root, blob in await held_blobs(user):
        path = f"{root}/{blob.relative_path}"
        if path in listed:
            continue
        paths.append(path)
        jobs.append(
            (
                f"romm:retroarch_sync:held_md5:{user.id}:{path}:{blob.size}:{blob.mtime}",
                partial(_md5, disk_path(user, path)),
            )
        )

    digests = await sync_handler.cached_hashes(jobs)
    entries = manifest + [
        {"path": path, "hash": digest}
        for path, digest in zip(paths, digests, strict=True)
        if digest
    ]
    entries.sort(key=lambda entry: entry["path"])
    return entries


async def listed_paths(
    user: User, tree: AssetKind, exclude: Iterable[str]
) -> list[str]:
    """`tree`'s held paths for a PROPFIND listing, minus those already listed."""
    skip = set(exclude)
    return [
        path
        for path in await held_paths(user)
        if path.startswith(f"{tree}/") and path not in skip
    ]


def parse_backup_path(path: str) -> RetroArchBackupPath | None:
    """A backup path, including one whose source only a held upload can live at."""
    if backup := sync_handler.parse_backup_path(path):
        return backup
    match = _BACKUP_PATH.fullmatch(path)
    if not match or "\\" in path:
        return None
    source = match[1]
    return (
        RetroArchBackupPath(source, match[2]) if client_path(source) == source else None
    )


def adoptable(
    paths: Iterable[str], can_see: Callable[[Rom], bool]
) -> list[tuple[str, RetroArchSyncPath, Rom]]:
    """The held paths a visible ROM now owns, each state before its screenshot."""
    parsed_paths = [
        (path, parsed)
        for path in paths
        if (parsed := sync_handler.parse_retroarch_sync_path(path))
    ]
    names_by_core: defaultdict[frozenset[str], set[str]] = defaultdict(set)
    for _, parsed in parsed_paths:
        names_by_core[core_platforms(parsed.emulator)].add(
            sync_handler.game_name_from_file_name(parsed.kind, parsed.file_name)
        )
    if not names_by_core:
        return []

    owners = sync_handler.resolve_roms(names_by_core, can_see, by_file_name=True)
    found = []
    for path, parsed in parsed_paths:
        rom = owners[core_platforms(parsed.emulator)].get(
            sync_handler.game_name_from_file_name(parsed.kind, parsed.file_name)
        )
        if rom:
            found.append((path, parsed, rom))
    found.sort(key=lambda item: (item[1].is_state_screenshot, item[0]))
    return found


async def same_content(file: Path, stored_path: str) -> bool:
    """Whether a held file holds the same bytes as a stored asset file."""
    held_md5 = await _md5(str(file.relative_to(fs_retroarch_sync_handler.base_path)))
    with suppress(OSError, ValueError):
        return held_md5 is not None and held_md5 == (
            await fs_asset_handler.compute_file_md5(stored_path)
        )
    return False


def _library_stamp() -> tuple[object, ...]:
    """Changes whenever a ROM or a ROM file is added, removed or updated."""
    with sync_session.begin() as session:
        roms = session.execute(select(func.count(Rom.id), func.max(Rom.updated_at)))
        files = session.execute(
            select(func.count(RomFile.id), func.max(RomFile.updated_at))
        )
        return (*roms.one(), *files.one())


async def adoption_stamp(user: User) -> str | None:
    """A digest of the user's held files and the library, or None when nothing is held."""
    blobs = [
        (root, blob.relative_path, blob.size, blob.mtime)
        for root, blob in await held_blobs(user)
    ]
    if not blobs:
        return None
    library = await asyncio.to_thread(_library_stamp)
    return hashlib.md5(
        repr((sorted(blobs), library)).encode(), usedforsecurity=False
    ).hexdigest()


def _adoption_key(user: User) -> str:
    return f"romm:retroarch_sync:held_adoption:{user.id}"


async def adoption_tried(user: User, stamp: str) -> bool:
    """Whether adoption already ran against this exact held set and library."""
    tried = await async_cache.get(_adoption_key(user))
    if isinstance(tried, bytes):
        tried = tried.decode()
    return tried == stamp


async def remember_adoption(user: User, stamp: str) -> None:
    await async_cache.set(_adoption_key(user), stamp, ex=ADOPTION_RETRY_SECONDS)
