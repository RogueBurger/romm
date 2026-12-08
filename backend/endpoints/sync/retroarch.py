"""WebDAV surface for RetroArch Cloud Sync, plus read-only browsing for generic clients."""

import asyncio
import os
import uuid
from collections import defaultdict
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager, suppress
from functools import partial
from pathlib import Path
from tempfile import SpooledTemporaryFile
from urllib.parse import quote, unquote, urlsplit

from fastapi import APIRouter, Request, Response, UploadFile, status
from fastapi.responses import JSONResponse, RedirectResponse

from config import SYNC_RETROARCH_HOLD_UNMATCHED
from handler.asset_store import remove_save
from handler.auth.constants import Scope
from handler.auth.dependencies import get_permissions
from handler.auth.permissions import ResolvedPermissions
from handler.database import (
    db_screenshot_handler,
    db_snapshot_handler,
    db_state_handler,
)
from handler.filesystem import fs_asset_handler, fs_retroarch_sync_handler
from handler.filesystem.assets_handler import build_asset_file_response
from handler.filesystem.base_handler import FSHandler
from handler.scan_handler import scan_screenshot, scan_state
from handler.sync.retroarch import browser, held, psp, sync_handler
from handler.sync.retroarch.device import touch_retroarch_device
from handler.sync.retroarch.sync_handler import (
    MANIFEST_FILE_NAME,
    AssetKind,
    RetroArchSyncPath,
)
from logger.formatter import BLUE
from logger.formatter import highlight as hl
from logger.logger import log
from models.assets import Save, Screenshot, State
from models.rom import Rom
from models.user import User
from utils.filesystem import check_filename_length, sanitize_filename

router = APIRouter(prefix="/retroarch")

ALLOWED_METHODS = (
    "OPTIONS, PROPFIND, GET, HEAD, PUT, DELETE, MKCOL, MOVE, COPY, LOCK, UNLOCK"
)

# Starlette's own threshold for spooling a multipart upload to disk.
_BODY_MEMORY_MAX_BYTES = 1024 * 1024


class _BodyTooLarge(Exception):
    pass


# RetroArch logs failure responses from a fixed-size buffer, and a large body
# has been observed to corrupt its heap.
def _empty(status_code: int, headers: dict[str, str] | None = None) -> Response:
    return Response(status_code=status_code, headers=headers)


def _is_game_library_path(file_path: str, include_root: bool = False) -> bool:
    parts = sync_handler.split_segments(file_path)
    if parts is None:
        return False
    return parts[:1] == ["roms"] or (include_root and not parts)


def _unauthorized() -> Response:
    return _empty(
        status.HTTP_401_UNAUTHORIZED,
        {"WWW-Authenticate": 'Basic realm="RomM Cloud Sync"'},
    )


def _authorize(
    request: Request, scope: Scope, kiosk_allowed: bool = False
) -> Response | None:
    """The 401 challenge or 403 to send instead, which WebDAV clients need over `@protected_route`'s."""
    # RetroArch only sends credentials once challenged, so the anonymous kiosk
    # guest is challenged everywhere outside the game library.
    if not request.user.is_authenticated or (
        request.user.is_kiosk_guest and not kiosk_allowed
    ):
        return _unauthorized()

    if scope not in request.auth.scopes:
        return _empty(status.HTTP_403_FORBIDDEN)

    return None


@asynccontextmanager
async def _request_body(
    request: Request, max_size: int = 0
) -> AsyncIterator[UploadFile]:
    """The request body, spooled to disk past 1 MiB.

    Args:
        max_size: A cap tighter than UploadSizeLimitMiddleware's, if any.

    Raises:
        _BodyTooLarge: The body streamed past `max_size`.
    """
    body = UploadFile(
        SpooledTemporaryFile(max_size=_BODY_MEMORY_MAX_BYTES)  # type: ignore[arg-type]
    )
    try:
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if max_size and size > max_size:
                raise _BodyTooLarge
            await body.write(chunk)

        await body.seek(0)
        yield body
    finally:
        await body.close()


@asynccontextmanager
async def _rewound(body: UploadFile) -> AsyncIterator[UploadFile]:
    """An already read body from its start, left open for its owner to close."""
    await body.seek(0)
    yield body


OpenBody = Callable[[], AbstractAsyncContextManager[UploadFile]]


def _parse_backup_path(path: str) -> sync_handler.RetroArchBackupPath | None:
    if SYNC_RETROARCH_HOLD_UNMATCHED:
        return held.parse_backup_path(path)
    return sync_handler.parse_backup_path(path)


def _can_read_roms(request: Request) -> bool:
    return Scope.ROMS_READ in request.auth.scopes


def _rom_visibility(request: Request) -> Callable[[Rom], bool]:
    # Permissions are resolved on first use, which every caller makes in a thread.
    return lambda rom: get_permissions(request).can_see_rom(rom)


async def _resolve_rom(request: Request, parsed: RetroArchSyncPath) -> Rom | None:
    game_name = sync_handler.game_name_from_file_name(parsed.kind, parsed.file_name)
    return await asyncio.to_thread(
        sync_handler.resolve_rom,
        game_name,
        _rom_visibility(request),
        emulator=parsed.emulator,
        by_file_name=True,
    )


def _unheld[A: (Save, State)](assets: Sequence[A]) -> list[A]:
    """The rows no sync channel holds: RetroArch reads a held row but never changes it."""
    held = db_snapshot_handler.get_frozen_ids(assets)
    return [asset for asset in assets if asset.id not in held]


async def _get_asset(
    user: User, rom: Rom, parsed: RetroArchSyncPath
) -> Save | State | Screenshot | None:
    asset = await asyncio.to_thread(_find_asset, user, rom, parsed)
    # A file deleted outside RomM hides any older asset at this path until flagged.
    while (
        asset
        and not asset.missing_from_fs
        and await asyncio.to_thread(sync_handler.flag_if_missing, asset)
    ):
        asset = await asyncio.to_thread(_find_asset, user, rom, parsed)
    return asset


def _find_asset(
    user: User, rom: Rom, parsed: RetroArchSyncPath
) -> Save | State | Screenshot | None:
    if parsed.is_state_screenshot:
        return sync_handler.resolve_state_screenshot_by_slot(
            user, rom, parsed.emulator, parsed.file_name
        )

    if parsed.kind == "saves":
        return sync_handler.resolve_save(user, rom, parsed.emulator, parsed.file_name)

    # The requested name is the canonical slot name, which a web-player state's
    # own file name won't match, so the slot is resolved instead.
    return sync_handler.resolve_state_by_slot(
        user, rom, parsed.emulator, parsed.file_name
    )


def _find_rom_file(
    request: Request, slug: str, file_name: str
) -> browser.RomFile | None:
    return browser.find_rom_file(slug, file_name, get_permissions(request))


def _serve(handler: FSHandler, path: str, filename: str) -> Response:
    try:
        resolved_path = handler.validate_path(path)
    except ValueError:
        return _empty(status.HTTP_404_NOT_FOUND)

    if not resolved_path.is_file():
        return _empty(status.HTTP_404_NOT_FOUND)

    return build_asset_file_response(resolved_path, filename=filename)


@router.api_route("/{file_path:path}", methods=["OPTIONS"], include_in_schema=False)
def retroarch_sync_options(request: Request, file_path: str) -> Response:
    """Advertise DAV support. RetroArch stats the base URL before syncing."""
    denied = _authorize(request, Scope.ASSETS_READ)
    if denied:
        return denied

    return _empty(
        status.HTTP_200_OK,
        # Some clients (reportedly iOS Files) won't mount a server without
        # class 2 locking, even read-only.
        {"DAV": "1, 2", "Allow": ALLOWED_METHODS, "MS-Author-Via": "DAV"},
    )


@router.api_route("/{file_path:path}", methods=["LOCK"], include_in_schema=False)
def retroarch_sync_lock(request: Request, file_path: str) -> Response:
    """Always-granted fake lock, for clients that won't mount without one."""
    denied = _authorize(request, Scope.ASSETS_READ)
    if denied:
        return denied

    token = f"opaquelocktoken:{uuid.uuid4()}"
    body = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<D:prop xmlns:D="DAV:"><D:lockdiscovery><D:activelock>'
        "<D:locktype><D:write/></D:locktype>"
        "<D:lockscope><D:exclusive/></D:lockscope>"
        "<D:depth>0</D:depth>"
        "<D:timeout>Second-3600</D:timeout>"
        f"<D:locktoken><D:href>{token}</D:href></D:locktoken>"
        "</D:activelock></D:lockdiscovery></D:prop>"
    )
    return Response(
        content=body,
        media_type="text/xml; charset=utf-8",
        headers={"Lock-Token": f"<{token}>"},
    )


@router.api_route("/{file_path:path}", methods=["UNLOCK"], include_in_schema=False)
def retroarch_sync_unlock(request: Request, file_path: str) -> Response:
    denied = _authorize(request, Scope.ASSETS_READ)
    if denied:
        return denied

    return _empty(status.HTTP_204_NO_CONTENT)


@router.api_route("/{file_path:path}", methods=["PROPFIND"], include_in_schema=False)
async def retroarch_sync_propfind(request: Request, file_path: str) -> Response:
    """Read-only browsing of `roms/` and the manifest's `saves/` and `states/`, for generic clients."""
    denied = _authorize(
        request,
        Scope.ASSETS_READ,
        kiosk_allowed=_is_game_library_path(file_path, include_root=True),
    )
    if denied:
        return denied

    depth = 0 if request.headers.get("depth") == "0" else 1
    parts = sync_handler.split_segments(file_path)
    if parts is None:
        return _empty(status.HTTP_404_NOT_FOUND)

    if parts and parts[0] == "roms" and not _can_read_roms(request):
        return _empty(status.HTTP_403_FORBIDDEN)

    entries: list[browser.PropfindEntry] | None
    if not parts:
        entries = [_collection_entry("")]
        if depth != 0:
            if _can_read_roms(request):
                entries.append(_collection_entry("roms"))
            if not request.user.is_kiosk_guest:
                entries += [_collection_entry("saves"), _collection_entry("states")]
    elif parts[0] == "roms":
        entries = await asyncio.to_thread(_roms_listing, request, parts, depth)
    elif parts[0] in ("saves", "states"):
        entries = await _save_state_listing(
            parts, depth, request.user, _rom_visibility(request)
        )
    else:
        entries = None

    if entries is None:
        return _empty(status.HTTP_404_NOT_FOUND)

    body = browser.build_multistatus(entries)
    return Response(
        content=body,
        status_code=207,
        # Some Apple WebDAV clients reportedly fail to parse application/xml.
        media_type="text/xml; charset=utf-8",
    )


def _roms_listing(
    request: Request, parts: list[str], depth: int
) -> list[browser.PropfindEntry] | None:
    permissions = get_permissions(request)
    if len(parts) == 1:
        entries = [_collection_entry("roms")]
        if depth != 0:
            entries += [
                _collection_entry(f"roms/{p.fs_slug}", p.name)
                for p in browser.list_platforms(permissions)
            ]
        return entries
    if len(parts) == 2:
        return _platform_listing(parts[1], depth, permissions)
    if len(parts) == 3:
        return _rom_file_entry(parts[1], parts[2], permissions)
    return None


def _collection_entry(
    path: str, display_name: str | None = None
) -> browser.PropfindEntry:
    return browser.PropfindEntry(
        href=f"{path}/" if path else "",
        is_collection=True,
        display_name=path.rsplit("/", 1)[-1] if display_name is None else display_name,
    )


def _rom_file_propfind_entry(slug: str, file: browser.RomFile) -> browser.PropfindEntry:
    return browser.PropfindEntry(
        href=f"roms/{slug}/{file.display_name}",
        is_collection=False,
        display_name=file.display_name,
        content_length=file.size_bytes,
        last_modified=file.updated_at,
    )


def _platform_listing(
    slug: str, depth: int, permissions: ResolvedPermissions
) -> list[browser.PropfindEntry] | None:
    platform = browser.find_platform(slug, permissions)
    if not platform:
        return None

    self_entry = _collection_entry(f"roms/{slug}", platform.name)
    if depth == 0:
        return [self_entry]

    return [self_entry] + [
        _rom_file_propfind_entry(slug, file)
        for file in browser.list_rom_files(platform, permissions)
    ]


def _rom_file_entry(
    slug: str, file_name: str, permissions: ResolvedPermissions
) -> list[browser.PropfindEntry] | None:
    file = browser.find_rom_file(slug, file_name, permissions)
    return [_rom_file_propfind_entry(slug, file)] if file else None


async def _save_state_listing(
    parts: list[str], depth: int, user: User, can_see: Callable[[Rom], bool]
) -> list[browser.PropfindEntry] | None:
    tree: AssetKind = "saves" if parts[0] == "saves" else "states"
    paths = await sync_handler.list_manifest_paths(user, can_see, tree)
    if SYNC_RETROARCH_HOLD_UNMATCHED:
        paths += await held.listed_paths(user, tree, paths)
    clean = "/".join(parts)

    if clean in paths:
        return [_manifest_file_entry(clean)]

    prefix = f"{clean}/"
    has_children = any(path.startswith(prefix) for path in paths)
    if len(parts) > 1 and not has_children:
        return None

    self_entry = _collection_entry(clean)
    if depth == 0:
        return [self_entry]

    child_folders: set[str] = set()
    child_files = []
    for path in paths:
        if not path.startswith(prefix):
            continue
        rest = path[len(prefix) :]
        if "/" in rest:
            child_folders.add(rest.split("/", 1)[0])
        else:
            child_files.append(path)

    return (
        [self_entry]
        + [_collection_entry(f"{clean}/{folder}") for folder in sorted(child_folders)]
        + [_manifest_file_entry(path) for path in child_files]
    )


def _manifest_file_entry(path: str) -> browser.PropfindEntry:
    return browser.PropfindEntry(
        href=path,
        is_collection=False,
        display_name=path.rsplit("/", 1)[-1],
    )


@router.api_route("/{file_path:path}", methods=["GET", "HEAD"], include_in_schema=False)
async def retroarch_sync_get(request: Request, file_path: str) -> Response:
    """Serve the manifest, or the bytes of a single save/state."""
    denied = _authorize(
        request, Scope.ASSETS_READ, kiosk_allowed=_is_game_library_path(file_path)
    )
    if denied:
        return denied

    if backup := _parse_backup_path(file_path):
        rom = None
        if parsed_backup := sync_handler.parse_retroarch_sync_path(backup.source):
            rom = await _resolve_rom(request, parsed_backup)
            # A held file's backups are kept with the blobs'.
            if not rom and not SYNC_RETROARCH_HOLD_UNMATCHED:
                return _empty(status.HTTP_404_NOT_FOUND)
        return _serve(
            fs_retroarch_sync_handler,
            sync_handler.user_backup_path(request.user, rom, backup),
            os.path.basename(file_path),
        )

    if file_path.strip("/") == MANIFEST_FILE_NAME:
        await asyncio.to_thread(touch_retroarch_device, request.user)
        if SYNC_RETROARCH_HOLD_UNMATCHED:
            await _adopt_held(request)
        manifest = await sync_handler.build_manifest(
            request.user, _rom_visibility(request)
        )
        if SYNC_RETROARCH_HOLD_UNMATCHED:
            manifest = await held.with_held_entries(request.user, manifest)
        return JSONResponse(content=manifest)

    blob_path = sync_handler.parse_retroarch_sync_blob_path(file_path)
    if blob_path:
        return _serve(
            fs_retroarch_sync_handler,
            sync_handler.user_blob_path(request.user, blob_path),
            os.path.basename(blob_path),
        )

    psp_path = psp.resolve_psp_path(file_path)
    if psp_path == "ignore":
        return _empty(status.HTTP_404_NOT_FOUND)
    if psp_path:
        data = await psp.get_psp_file(request.user, psp_path, _rom_visibility(request))
        if data is None:
            return _empty(status.HTTP_404_NOT_FOUND)
        return Response(content=data, media_type="application/octet-stream")

    rom_parts = sync_handler.split_segments(file_path)
    if rom_parts and len(rom_parts) == 3 and rom_parts[0] == "roms":
        if not _can_read_roms(request):
            return _empty(status.HTTP_403_FORBIDDEN)

        file = await asyncio.to_thread(
            _find_rom_file, request, rom_parts[1], rom_parts[2]
        )
        if not file:
            return _empty(status.HTTP_404_NOT_FOUND)

        # The content endpoint already handles Range, the multi-file zip cache
        # and nginx X-Accel-Redirect. Basic Auth carries over on the redirect.
        return RedirectResponse(
            url=f"/api/roms/{file.rom_id}/content/{quote(file.display_name)}",
            status_code=status.HTTP_307_TEMPORARY_REDIRECT,
        )

    response = await _get_stored(request, file_path)
    if (
        response.status_code == status.HTTP_404_NOT_FOUND
        and SYNC_RETROARCH_HOLD_UNMATCHED
        and (held_file := held.held_file(request.user, file_path))
    ):
        return build_asset_file_response(held_file, filename=held_file.name)
    return response


async def _get_stored(request: Request, file_path: str) -> Response:
    """The save, state or screenshot RomM stores at a client path."""
    parsed = sync_handler.parse_retroarch_sync_path(file_path)
    if not parsed:
        return _empty(status.HTTP_404_NOT_FOUND)

    rom = await _resolve_rom(request, parsed)
    if not rom:
        return _empty(status.HTTP_404_NOT_FOUND)

    asset = await _get_asset(request.user, rom, parsed)
    if not asset:
        return _empty(status.HTTP_404_NOT_FOUND)

    return _serve(fs_asset_handler, asset.full_path, asset.file_name)


def _backup_destination(
    request: Request, source: str
) -> sync_handler.RetroArchBackupPath | None:
    """The backup of `source` the `Destination` header names."""
    try:
        path = unquote(
            urlsplit(request.headers.get("Destination", "")).path, errors="strict"
        )
    except ValueError:
        return None
    # Only the tail is read, since a reverse proxy may rewrite the host and prefix.
    start = path.rfind(f"/deleted/{source}-")
    backup = _parse_backup_path(path[start + 1 :]) if start >= 0 else None
    return backup if backup and backup.source == source else None


async def _backup_source(
    request: Request, file_path: str, *, replaced: bool
) -> tuple[Path, Rom | None] | None:
    """The stored file at `file_path`, or the one an upload there writes over when
    `replaced`, with the ROM it belongs to."""
    rom = None
    if blob := sync_handler.parse_retroarch_sync_blob_path(file_path):
        handler: FSHandler = fs_retroarch_sync_handler
        source = sync_handler.user_blob_path(request.user, blob)
    else:
        parsed = sync_handler.parse_retroarch_sync_path(file_path)
        if not parsed or not (rom := await _resolve_rom(request, parsed)):
            return None
        if replaced:
            target = await asyncio.to_thread(
                sync_handler.upload_target_path, request.user, rom, parsed
            )
        else:
            asset = await _get_asset(request.user, rom, parsed)
            target = asset.full_path if asset else None
        if not target:
            return None
        handler, source = fs_asset_handler, target

    try:
        source_path = handler.validate_path(source)
    except ValueError:
        return None
    if not await asyncio.to_thread(source_path.is_file):
        return None
    return source_path, rom


def _held_backup_source(request: Request, file_path: str) -> tuple[Path, None] | None:
    if not SYNC_RETROARCH_HOLD_UNMATCHED:
        return None
    held_file = held.held_file(request.user, file_path)
    return (held_file, None) if held_file else None


async def _publish_backup(
    request: Request,
    rom: Rom | None,
    backup: sync_handler.RetroArchBackupPath,
    source: Path,
    overwrite: bool,
) -> Response:
    try:
        replaced = await sync_handler.publish_backup(
            request.user, rom, backup, source, overwrite=overwrite
        )
    except FileExistsError:
        return _empty(status.HTTP_412_PRECONDITION_FAILED)
    except ValueError:
        return _empty(status.HTTP_409_CONFLICT)
    if replaced is None:
        return _empty(status.HTTP_409_CONFLICT)
    return _empty(status.HTTP_204_NO_CONTENT if replaced else status.HTTP_201_CREATED)


def _overwrite(request: Request) -> bool | None:
    """The `Overwrite` header as a bool, or None when it is malformed."""
    value = request.headers.get("Overwrite", "T").strip().upper()
    return {"T": True, "F": False}.get(value)


@router.api_route("/{file_path:path}", methods=["COPY"], include_in_schema=False)
async def retroarch_sync_copy(request: Request, file_path: str) -> Response:
    """Back up the file an upload to `file_path` would write over."""
    denied = _authorize(request, Scope.ASSETS_WRITE) or _authorize(
        request, Scope.ASSETS_READ
    )
    if denied:
        return denied

    # RetroArch goes on to upload after a 404, which is right whenever nothing
    # would be written over.
    found = await _backup_source(
        request, file_path, replaced=True
    ) or _held_backup_source(request, file_path)
    if not found:
        return _empty(status.HTTP_404_NOT_FOUND)

    source, rom = found
    backup = _backup_destination(request, file_path)
    overwrite = _overwrite(request)
    if backup is None or overwrite is None:
        return _empty(status.HTTP_400_BAD_REQUEST)
    return await _publish_backup(request, rom, backup, source, overwrite)


@router.api_route("/{file_path:path}", methods=["PUT"], include_in_schema=False)
async def retroarch_sync_put(request: Request, file_path: str) -> Response:
    """Store an uploaded save/state against the ROM its file name points at."""
    denied = _authorize(request, Scope.ASSETS_WRITE)
    if denied:
        return denied

    # The manifest is derived from the database on every read, so the client's
    # copy is accepted and dropped.
    if file_path.strip("/") == MANIFEST_FILE_NAME:
        return _empty(status.HTTP_204_NO_CONTENT)

    blob_path = sync_handler.parse_retroarch_sync_blob_path(file_path)
    if blob_path:
        disk_path = sync_handler.user_blob_path(request.user, blob_path)
        async with _request_body(request) as body:
            try:
                existed = await fs_retroarch_sync_handler.file_exists(disk_path)
                await fs_retroarch_sync_handler.write_file(
                    file=body,
                    path=os.path.dirname(disk_path),
                    filename=os.path.basename(disk_path),
                )
            except ValueError:
                return _empty(status.HTTP_409_CONFLICT)

        return _empty(
            status.HTTP_204_NO_CONTENT if existed else status.HTTP_201_CREATED
        )

    psp_path = psp.resolve_psp_path(file_path)
    if psp_path == "ignore":
        # PSP engine cache file (shader cache etc.), not save data.
        return _empty(status.HTTP_204_NO_CONTENT)
    if psp_path:
        # Bundle members are merged in memory, so the bundle limit caps the body.
        try:
            async with _request_body(
                request, psp.BUNDLE_MAX_UNCOMPRESSED_BYTES
            ) as body:
                content = await body.read()
        except _BodyTooLarge:
            return _empty(status.HTTP_413_CONTENT_TOO_LARGE)

        try:
            await psp.put_psp_file(
                request.user, psp_path, content, _rom_visibility(request)
            )
        except psp.PspFolderUnresolved, psp.PspBundleInvalid, ValueError:
            return _empty(status.HTTP_409_CONFLICT)
        return _empty(status.HTTP_201_CREATED)

    if not SYNC_RETROARCH_HOLD_UNMATCHED:
        return await _store_upload(request, file_path, partial(_request_body, request))

    # Read once, so an upload RomM cannot file under a ROM can still be held.
    async with _request_body(request) as body:
        response = await _store_upload(request, file_path, partial(_rewound, body))
        if response.status_code != status.HTTP_409_CONFLICT:
            return response
        replaced = await held.store(request.user, file_path, body)

    if replaced is None:
        return response
    log.info(f"Cloud sync upload {hl(file_path)} held until a ROM matches it")
    return _empty(status.HTTP_204_NO_CONTENT if replaced else status.HTTP_201_CREATED)


async def _store_upload(
    request: Request, file_path: str, open_body: OpenBody
) -> Response:
    """File an upload with the ROM its name points at."""
    parsed = sync_handler.parse_retroarch_sync_path(file_path)
    if not parsed:
        return _empty(status.HTTP_409_CONFLICT)

    # Stored under the client's exact name, or the manifest would advertise a
    # different path than the one the client uploaded.
    file_name = parsed.file_name
    try:
        if sanitize_filename(file_name) != file_name:
            return _empty(status.HTTP_409_CONFLICT)
        check_filename_length(file_name)
    except ValueError:
        return _empty(status.HTTP_409_CONFLICT)

    rom = await _resolve_rom(request, parsed)
    if not rom:
        log.warning(f"Cloud sync upload {hl(file_path)} matches no ROM in the library")
        return _empty(status.HTTP_409_CONFLICT)

    log.info(f"Cloud sync upload {hl(file_name)} for {hl(str(rom.name), color=BLUE)}")

    if parsed.is_state_screenshot:
        # Written under the owning state's real name and emulator, which may
        # differ from the canonical ones, so an existing screenshot is updated.
        screenshot_file_name, screenshot_emulator, served = await asyncio.to_thread(
            sync_handler.screenshot_upload_target,
            request.user,
            rom,
            parsed.emulator,
            file_name,
        )
        try:
            check_filename_length(screenshot_file_name)
        except ValueError:
            return _empty(status.HTTP_409_CONFLICT)

        screenshot_path = sync_handler.state_screenshot_dir(
            request.user, rom, screenshot_emulator
        )
        async with open_body() as body:
            if served and await sync_handler.screenshot_sent_back(served, body):
                return _empty(status.HTTP_204_NO_CONTENT)
            await fs_asset_handler.write_file(
                file=body, path=screenshot_path, filename=screenshot_file_name
            )

        scanned_screenshot = await scan_screenshot(
            file_name=screenshot_file_name,
            user=request.user,
            platform_fs_slug=rom.platform.fs_slug,
            rom_id=rom.id,
            emulator=screenshot_emulator,
        )
        created = await asyncio.to_thread(
            _record_screenshot,
            request.user,
            rom,
            scanned_screenshot,
            screenshot_file_name,
            screenshot_path,
        )
        return _empty(
            status.HTTP_201_CREATED if created else status.HTTP_204_NO_CONTENT
        )

    if parsed.kind == "saves":
        return await _put_save(request, rom, parsed, open_body)

    slot, existing, asset_path, write_file_name, emulator = await asyncio.to_thread(
        sync_handler.state_upload_target, request.user, rom, parsed
    )
    try:
        check_filename_length(write_file_name)
    except ValueError:
        return _empty(status.HTTP_409_CONFLICT)

    async with open_body() as body:
        content_hash, is_copy = await sync_handler.check_against_capture(slot, body)
        if is_copy:
            return _empty(status.HTTP_204_NO_CONTENT)
        await fs_asset_handler.write_file(
            file=body, path=asset_path, filename=write_file_name
        )

    scanned = await scan_state(
        file_name=write_file_name,
        user=request.user,
        platform_fs_slug=rom.platform.fs_slug,
        rom_id=rom.id,
        emulator=emulator,
        content_hash=content_hash,
    )
    await asyncio.to_thread(_record_state, request.user, rom, parsed, existing, scanned)
    # The row moves with the bytes when it was filed elsewhere, e.g. under the
    # ROM's previous platform folder.
    if existing and existing.file_path != scanned.file_path:
        with suppress(FileNotFoundError):
            await fs_asset_handler.remove_file(file_path=existing.full_path)

    # `last_played` is left alone on purpose: a first sync uploads the whole
    # backlog at once, which would stamp every game as just-played.
    return _empty(status.HTTP_204_NO_CONTENT if existing else status.HTTP_201_CREATED)


def _record_screenshot(
    user: User, rom: Rom, scanned: Screenshot, file_name: str, file_path: str
) -> bool:
    """Upsert a state screenshot's row, returning whether it was created."""
    existing = next(
        (
            shot
            for shot in db_screenshot_handler.get_screenshots(
                user_id=user.id, rom_ids={rom.id}
            )
            if shot.file_name == file_name and shot.file_path == file_path
        ),
        None,
    )
    if existing:
        db_screenshot_handler.update_screenshot(
            existing.id,
            {"file_size_bytes": scanned.file_size_bytes, "missing_from_fs": False},
        )
        return False

    scanned.rom_id = rom.id
    scanned.user_id = user.id
    db_screenshot_handler.add_screenshot(screenshot=scanned)
    return True


def _record_state(
    user: User,
    rom: Rom,
    parsed: RetroArchSyncPath,
    existing: State | None,
    scanned: State,
) -> None:
    """Point the existing row at the freshly written bytes, or add a new one."""
    if existing:
        db_state_handler.update_state(
            existing.id,
            {
                "file_size_bytes": scanned.file_size_bytes,
                "file_path": scanned.file_path,
                "content_hash": scanned.content_hash,
                "missing_from_fs": False,
            },
        )
        return

    scanned.rom_id = rom.id
    scanned.user_id = user.id
    scanned.emulator = parsed.emulator
    db_state_handler.add_state(state=scanned)


async def _put_save(
    request: Request, rom: Rom, parsed: RetroArchSyncPath, open_body: OpenBody
) -> Response:
    async with open_body() as body:
        try:
            stored = await sync_handler.store_save(
                request.user, rom, parsed.emulator, parsed.file_name, body
            )
        except ValueError:
            return _empty(status.HTTP_409_CONFLICT)
        except sync_handler.SaveHeld:
            return _empty(status.HTTP_423_LOCKED)

    return _empty(
        status.HTTP_201_CREATED if stored == "created" else status.HTTP_204_NO_CONTENT
    )


@router.api_route(
    "/{file_path:path}", methods=["DELETE", "MOVE"], include_in_schema=False
)
async def retroarch_sync_delete(request: Request, file_path: str) -> Response:
    """Drop a save/state the client no longer has."""
    denied = _authorize(request, Scope.ASSETS_WRITE)
    if denied:
        return denied

    # RetroArch's non-destructive mode MOVEs a file under `deleted/`: it is backed
    # up there, then dropped, as keeping the row would push it back on next sync.
    if request.method == "MOVE" and (backup := _backup_destination(request, file_path)):
        overwrite = _overwrite(request)
        if overwrite is None:
            return _empty(status.HTTP_400_BAD_REQUEST)
        if found := await _backup_source(
            request, file_path, replaced=False
        ) or _held_backup_source(request, file_path):
            source, rom = found
            published = await _publish_backup(request, rom, backup, source, overwrite)
            if published.status_code >= status.HTTP_400_BAD_REQUEST:
                return published

    blob_path = sync_handler.parse_retroarch_sync_blob_path(file_path)
    if blob_path:
        try:
            await fs_retroarch_sync_handler.remove_file(
                file_path=sync_handler.user_blob_path(request.user, blob_path)
            )
        except FileNotFoundError:
            return _empty(status.HTTP_404_NOT_FOUND)

        return _empty(status.HTTP_204_NO_CONTENT)

    psp_path = psp.resolve_psp_path(file_path)
    if psp_path:
        if psp_path != "ignore":
            await psp.delete_psp_file(request.user, psp_path, _rom_visibility(request))
        return _empty(status.HTTP_204_NO_CONTENT)

    # A held copy goes too, or the manifest would list it again.
    removed = SYNC_RETROARCH_HOLD_UNMATCHED and await held.remove(
        request.user, file_path
    )
    response = await _delete_stored(request, file_path)
    if removed and response.status_code == status.HTTP_404_NOT_FOUND:
        return _empty(status.HTTP_204_NO_CONTENT)
    return response


async def _delete_stored(request: Request, file_path: str) -> Response:
    """Drop the save, state or screenshot RomM stores at a client path."""
    parsed = sync_handler.parse_retroarch_sync_path(file_path)
    if not parsed:
        return _empty(status.HTTP_404_NOT_FOUND)

    rom = await _resolve_rom(request, parsed)
    if not rom:
        return _empty(status.HTTP_404_NOT_FOUND)

    # A save or state a sync channel holds stays, answered as locked (WebDAV's 423).
    if parsed.kind == "saves":
        at_path = await asyncio.to_thread(
            sync_handler.saves_at_path,
            request.user,
            rom,
            parsed.emulator,
            parsed.file_name,
        )
        if not at_path:
            return _empty(status.HTTP_404_NOT_FOUND)
        saves = await asyncio.to_thread(_unheld, at_path)
        if not saves:
            return _empty(status.HTTP_423_LOCKED)

        log.info(f"Cloud sync delete {hl(parsed.file_name)} [{rom.platform_slug}]")
        for save in saves:
            await remove_save(save)
        return _empty(status.HTTP_204_NO_CONTENT)

    if parsed.is_state_screenshot:
        owning_state, screenshot = await asyncio.to_thread(
            sync_handler.slot_screenshot,
            request.user,
            rom,
            parsed.emulator,
            parsed.file_name,
        )
        if owning_state is None:
            return _empty(status.HTTP_404_NOT_FOUND)
        if owning_state.is_stream_capture:
            # A capture is never deleted here, so its screenshot stays too.
            return _empty(status.HTTP_204_NO_CONTENT)
        if not screenshot:
            return _empty(status.HTTP_404_NOT_FOUND)

        log.info(f"Cloud sync delete {hl(screenshot.file_name)} [{rom.platform_slug}]")
        await asyncio.to_thread(db_screenshot_handler.delete_screenshot, screenshot.id)
        with suppress(FileNotFoundError):
            await fs_asset_handler.remove_file(file_path=screenshot.full_path)
        return _empty(status.HTTP_204_NO_CONTENT)

    # Every alias in the slot goes, or an older one would resurface at this path.
    # Captures and held states stay, so the newest of them is served here next.
    slot = await asyncio.to_thread(
        sync_handler.slot_states,
        request.user,
        rom,
        parsed.emulator,
        parsed.file_name,
    )
    removable = await asyncio.to_thread(_unheld, slot.own)
    if not removable and slot.served_capture is None:
        return _empty(status.HTTP_423_LOCKED if slot.own else status.HTTP_404_NOT_FOUND)

    log.info(f"Cloud sync delete {hl(parsed.file_name)} [{rom.platform_slug}]")
    for state in removable:
        await asyncio.to_thread(db_state_handler.delete_state, state.id)
        with suppress(FileNotFoundError):
            await fs_asset_handler.remove_file(file_path=state.full_path)

    return _empty(status.HTTP_204_NO_CONTENT)


# One adoption pass per user at a time, so two devices syncing at once can't
# file the same held upload twice.
_adoption_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)


async def _adopt_held(request: Request) -> None:
    """File each held upload a ROM now owns with that ROM, never over a stored one.

    A held file whose path already serves the same bytes is dropped; one whose
    path serves different bytes is moved aside, untouched, for a person to sort.
    """
    user = request.user
    async with _adoption_locks[user.id]:
        stamp = await held.adoption_stamp(user)
        # Nothing held, or nothing changed since each held file was last tried.
        if stamp is None or await held.adoption_tried(user, stamp):
            return
        paths = await held.held_paths(user)
        found = await asyncio.to_thread(held.adoptable, paths, _rom_visibility(request))
        for path, parsed, rom in found:
            try:
                await _adopt_held_file(request, path, parsed, rom)
            except Exception as exc:  # noqa: BLE001 - a manifest must never fail on it
                log.warning(f"Cloud sync could not adopt held {hl(path)}: {exc}")
        if stamp := await held.adoption_stamp(user):
            await held.remember_adoption(user, stamp)


async def _adopt_held_file(
    request: Request, path: str, parsed: RetroArchSyncPath, rom: Rom
) -> None:
    user = request.user
    held_file = held.held_file(user, path)
    if held_file is None:
        return

    stored = await _get_asset(user, rom, parsed)
    if stored:
        if await held.same_content(held_file, stored.full_path):
            await held.remove(user, path)
            log.info(f"Cloud sync held {hl(path)} already stored, dropped the copy")
        else:
            parked = await held.park(user, path)
            log.warning(
                f"Cloud sync held {hl(path)} differs from the stored one, moved to {hl(parked)}"
            )
        return

    response = await _store_upload(request, path, partial(held.open_body, held_file))
    if response.status_code < status.HTTP_400_BAD_REQUEST:
        await held.remove(user, path)
        log.info(
            f"Cloud sync adopted held {hl(path)} for {hl(str(rom.name), color=BLUE)}"
        )


@router.api_route("/{file_path:path}", methods=["MKCOL"], include_in_schema=False)
def retroarch_sync_mkcol(request: Request, file_path: str) -> Response:
    """Accept directory creation: the layout is derived, and failing aborts the sync."""
    denied = _authorize(request, Scope.ASSETS_WRITE)
    if denied:
        return denied

    return _empty(status.HTTP_201_CREATED)
