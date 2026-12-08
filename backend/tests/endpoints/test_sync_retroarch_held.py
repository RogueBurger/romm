"""RetroArch Cloud Sync uploads held under SYNC_RETROARCH_HOLD_UNMATCHED."""

import hashlib
from pathlib import Path
from unittest import mock

import pytest
from fastapi import status
from fastapi.testclient import TestClient
from tests.factories import make_rom

from handler.auth.rom_visibility import UNRESTRICTED
from handler.database import db_rom_handler, db_save_handler, db_state_handler
from handler.filesystem import fs_asset_handler, fs_retroarch_sync_handler
from handler.middleware.upload_size_middleware import UploadSizeLimitMiddleware
from handler.sync.retroarch import held, sync_handler
from models.platform import Platform
from models.rom import Rom
from models.user import User

ADMIN_AUTH = ("test_admin", "test_admin_password")
EDITOR_AUTH = ("test_editor", "test_editor_password")
BASE = "/api/sync/retroarch"
MANIFEST = f"{BASE}/{sync_handler.MANIFEST_FILE_NAME}"

GOODTOOLS = "saves/Snes9x/Gamate Adventure (1991) [!].srm"
PIPELINE_CACHE = "saves/Beetle PSX HW/Beetle PSX HW/vulkan_pipeline_cache.bin"
STATE = "states/Snes9x/Gamate Adventure (1991) [!].state1"


@pytest.fixture(autouse=True)
def _isolated_sync_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Keep assets and sync files per test, since user ids repeat across test databases."""
    for handler, name in (
        (fs_asset_handler, "assets"),
        (fs_retroarch_sync_handler, "retroarch_sync"),
    ):
        base = (tmp_path / name).resolve()
        base.mkdir()
        monkeypatch.setattr(handler, "base_path", base)


@pytest.fixture
def hold(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("endpoints.sync.retroarch.SYNC_RETROARCH_HOLD_UNMATCHED", True)


def _md5(content: bytes) -> str:
    return hashlib.md5(content, usedforsecurity=False).hexdigest()


def _put(client: TestClient, path: str, content: bytes) -> int:
    status_code: int = client.put(
        f"{BASE}/{path}", content=content, auth=ADMIN_AUTH
    ).status_code
    return status_code


def _manifest(client: TestClient) -> dict[str, str]:
    response = client.get(MANIFEST, auth=ADMIN_AUTH)
    assert response.status_code == status.HTTP_200_OK
    return {entry["path"]: entry["hash"] for entry in response.json()}


def _held_dir(user: User) -> Path:
    return fs_retroarch_sync_handler.validate_path(
        sync_handler.user_blob_path(user, held.HELD_CATEGORY)
    )


def _conflicts_dir(user: User) -> Path:
    return fs_retroarch_sync_handler.validate_path(
        sync_handler.user_blob_path(user, held.CONFLICTS_CATEGORY)
    )


def _upload_cap(client: TestClient, max_size: int):
    app = client.app
    layer = app.middleware_stack or app.build_middleware_stack()  # type: ignore[attr-defined]
    app.middleware_stack = layer  # type: ignore[attr-defined]
    while layer is not None:
        if isinstance(layer, UploadSizeLimitMiddleware) and any(
            pattern.match(f"{BASE}/") for pattern in layer.paths
        ):
            return mock.patch.object(layer, "max_size", max_size)
        layer = getattr(layer, "app", None)
    raise AssertionError("No upload size limit guards /api/sync/retroarch")


def _add_rom(user: User, platform: Platform, stem: str) -> Rom:
    rom = make_rom(platform, stem, fs_extension="sfc")
    db_rom_handler.add_rom_user(rom_id=rom.id, user_id=user.id)
    return rom


class TestFlagOff:
    def test_unmatched_upload_is_still_refused(self, client, admin_user: User):
        assert _put(client, GOODTOOLS, b"sram") == status.HTTP_409_CONFLICT
        assert _put(client, PIPELINE_CACHE, b"cache") == status.HTTP_409_CONFLICT
        assert not _held_dir(admin_user).exists()
        assert GOODTOOLS not in _manifest(client)


@pytest.mark.usefixtures("hold")
class TestHolding:
    @pytest.mark.parametrize("path", [GOODTOOLS, PIPELINE_CACHE, STATE])
    def test_unmatched_upload_is_held_listed_and_served(
        self, client, admin_user: User, path: str
    ):
        assert _put(client, path, b"first") == status.HTTP_201_CREATED
        assert _put(client, path, b"second") == status.HTTP_204_NO_CONTENT

        assert _manifest(client)[path] == _md5(b"second")
        response = client.get(f"{BASE}/{path}", auth=ADMIN_AUTH)
        assert response.status_code == status.HTTP_200_OK
        assert response.content == b"second"
        assert (
            client.head(f"{BASE}/{path}", auth=ADMIN_AUTH).status_code
            == status.HTTP_200_OK
        )
        assert (_held_dir(admin_user) / path).read_bytes() == b"second"

    def test_a_name_sanitizing_would_change_is_held(self, client, admin_user: User):
        path = "saves/Snes9x/Who? (1991).srm"
        assert _put(client, path, b"sram") == status.HTTP_201_CREATED
        assert client.get(f"{BASE}/{path}", auth=ADMIN_AUTH).content == b"sram"

    def test_held_files_are_per_user(self, client, admin_user: User, editor_user):
        assert _put(client, GOODTOOLS, b"sram") == status.HTTP_201_CREATED

        response = client.get(f"{BASE}/{GOODTOOLS}", auth=EDITOR_AUTH)
        assert response.status_code == status.HTTP_404_NOT_FOUND
        editor_manifest = client.get(MANIFEST, auth=EDITOR_AUTH).json()
        assert all(entry["path"] != GOODTOOLS for entry in editor_manifest)

    @pytest.mark.parametrize(
        "path",
        [
            "saves/%2E%2E/%2E%2E/config/retroarch.cfg",
            "saves/Snes9x/%2E%2E/%2E%2E/%2E%2E/escape.srm",
            "deleted/saves/escape.srm",
            "saves/" + "/".join(["d"] * held.MAX_SEGMENTS) + "/deep.srm",
            f"saves/Snes9x/{'x' * 300}.srm",
        ],
    )
    def test_a_path_outside_the_held_area_is_still_refused(
        self, client, admin_user: User, tmp_path: Path, path: str
    ):
        assert _put(client, path, b"data") == status.HTTP_409_CONFLICT
        written = [p for p in tmp_path.rglob("*") if p.is_file()]
        assert written == []

    def test_the_upload_size_cap_still_applies(self, client, admin_user: User):
        with _upload_cap(client, 4):
            response = client.put(
                f"{BASE}/{GOODTOOLS}", content=b"too large", auth=ADMIN_AUTH
            )
        assert response.status_code == status.HTTP_413_CONTENT_TOO_LARGE
        assert not _held_dir(admin_user).exists()

    def test_delete_drops_the_held_file(self, client, admin_user: User):
        assert _put(client, PIPELINE_CACHE, b"cache") == status.HTTP_201_CREATED

        response = client.delete(f"{BASE}/{PIPELINE_CACHE}", auth=ADMIN_AUTH)

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert PIPELINE_CACHE not in _manifest(client)
        assert (
            client.get(f"{BASE}/{PIPELINE_CACHE}", auth=ADMIN_AUTH).status_code
            == status.HTTP_404_NOT_FOUND
        )
        assert (
            client.delete(f"{BASE}/{PIPELINE_CACHE}", auth=ADMIN_AUTH).status_code
            == status.HTTP_404_NOT_FOUND
        )

    @pytest.mark.parametrize("path", [GOODTOOLS, PIPELINE_CACHE])
    def test_a_held_file_is_backed_up_before_it_is_replaced(
        self, client, admin_user: User, path: str
    ):
        backup = f"{BASE}/deleted/{path}-261207-120000"
        assert _put(client, path, b"first") == status.HTTP_201_CREATED

        response = client.request(
            "COPY", f"{BASE}/{path}", headers={"Destination": backup}, auth=ADMIN_AUTH
        )
        assert response.status_code == status.HTTP_201_CREATED
        assert _put(client, path, b"second") == status.HTTP_204_NO_CONTENT

        assert client.get(backup, auth=ADMIN_AUTH).content == b"first"
        assert client.get(f"{BASE}/{path}", auth=ADMIN_AUTH).content == b"second"

    def test_move_to_deleted_backs_up_and_drops_the_held_file(
        self, client, admin_user: User
    ):
        backup = f"{BASE}/deleted/{GOODTOOLS}-261207-120000"
        assert _put(client, GOODTOOLS, b"sram") == status.HTTP_201_CREATED

        response = client.request(
            "MOVE",
            f"{BASE}/{GOODTOOLS}",
            headers={"Destination": backup},
            auth=ADMIN_AUTH,
        )

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert GOODTOOLS not in _manifest(client)
        assert client.get(backup, auth=ADMIN_AUTH).content == b"sram"

    def test_propfind_lists_held_files(self, client, admin_user: User):
        assert _put(client, PIPELINE_CACHE, b"cache") == status.HTTP_201_CREATED

        response = client.request(
            "PROPFIND",
            f"{BASE}/saves/Beetle PSX HW/Beetle PSX HW/",
            headers={"Depth": "1"},
            auth=ADMIN_AUTH,
        )

        assert response.status_code == 207
        assert "vulkan_pipeline_cache.bin" in response.text

    def test_a_matched_upload_is_stored_as_before(
        self, client, admin_user: User, rom: Rom
    ):
        assert _put(client, "saves/Snes9x/test_rom.srm", b"sram") == 201

        saves = db_save_handler.get_saves(
            user_id=admin_user.id, rom_ids=[rom.id], visibility=UNRESTRICTED
        )
        assert len(saves) == 1
        assert not _held_dir(admin_user).exists()


@pytest.mark.usefixtures("hold")
class TestAdoption:
    def test_a_rom_added_later_adopts_the_held_save(
        self, client, admin_user: User, platform: Platform
    ):
        assert _put(client, GOODTOOLS, b"sram") == status.HTTP_201_CREATED
        rom = _add_rom(admin_user, platform, "Gamate Adventure (1991) [!]")

        manifest = _manifest(client)

        assert manifest[GOODTOOLS] == _md5(b"sram")
        saves = db_save_handler.get_saves(
            user_id=admin_user.id, rom_ids=[rom.id], visibility=UNRESTRICTED
        )
        assert len(saves) == 1
        assert Path(
            fs_asset_handler.validate_path(saves[0].full_path)
        ).read_bytes() == (b"sram")
        assert not (_held_dir(admin_user) / GOODTOOLS).exists()
        assert client.get(f"{BASE}/{GOODTOOLS}", auth=ADMIN_AUTH).content == b"sram"

    def test_a_held_state_and_its_screenshot_are_adopted(
        self, client, admin_user: User, platform: Platform
    ):
        assert _put(client, f"{STATE}.png", b"png") == status.HTTP_201_CREATED
        assert _put(client, STATE, b"state") == status.HTTP_201_CREATED
        rom = _add_rom(admin_user, platform, "Gamate Adventure (1991) [!]")

        manifest = _manifest(client)

        states = db_state_handler.get_states(
            user_id=admin_user.id, rom_ids=[rom.id], visibility=UNRESTRICTED
        )
        assert len(states) == 1
        assert manifest[STATE] == _md5(b"state")
        assert manifest[f"{STATE}.png"] == _md5(b"png")
        assert not any(p.is_file() for p in _held_dir(admin_user).rglob("*"))

    def test_an_unparsable_path_stays_held(
        self, client, admin_user: User, platform: Platform
    ):
        assert _put(client, PIPELINE_CACHE, b"cache") == status.HTTP_201_CREATED
        _add_rom(admin_user, platform, "vulkan_pipeline_cache")

        assert _manifest(client)[PIPELINE_CACHE] == _md5(b"cache")
        assert (_held_dir(admin_user) / PIPELINE_CACHE).is_file()

    def test_identical_stored_bytes_drop_the_held_copy(
        self, client, admin_user: User, platform: Platform
    ):
        assert _put(client, GOODTOOLS, b"sram") == status.HTTP_201_CREATED
        _add_rom(admin_user, platform, "Gamate Adventure (1991) [!]")
        # Another device uploads the same bytes before this one fetches a manifest.
        assert _put(client, GOODTOOLS, b"sram") == status.HTTP_201_CREATED

        assert _manifest(client)[GOODTOOLS] == _md5(b"sram")
        assert not (_held_dir(admin_user) / GOODTOOLS).exists()
        assert not _conflicts_dir(admin_user).exists()

    def test_different_stored_bytes_park_the_held_copy(
        self, client, admin_user: User, platform: Platform
    ):
        assert _put(client, GOODTOOLS, b"held") == status.HTTP_201_CREATED
        rom = _add_rom(admin_user, platform, "Gamate Adventure (1991) [!]")
        assert _put(client, GOODTOOLS, b"stored") == status.HTTP_201_CREATED

        assert _manifest(client)[GOODTOOLS] == _md5(b"stored")

        assert not (_held_dir(admin_user) / GOODTOOLS).exists()
        parked = [p for p in _conflicts_dir(admin_user).rglob("*") if p.is_file()]
        assert [p.read_bytes() for p in parked] == [b"held"]
        assert parked[0].as_posix().endswith(GOODTOOLS)
        saves = db_save_handler.get_saves(
            user_id=admin_user.id, rom_ids=[rom.id], visibility=UNRESTRICTED
        )
        assert [
            Path(fs_asset_handler.validate_path(save.full_path)).read_bytes()
            for save in saves
        ] == [b"stored"]
        assert client.get(f"{BASE}/{GOODTOOLS}", auth=ADMIN_AUTH).content == b"stored"

    def test_a_rom_added_after_a_sync_is_still_adopted(
        self, client, admin_user: User, platform: Platform
    ):
        assert _put(client, GOODTOOLS, b"sram") == status.HTTP_201_CREATED
        assert _manifest(client)[GOODTOOLS] == _md5(b"sram")
        _add_rom(admin_user, platform, "Gamate Adventure (1991) [!]")

        assert _manifest(client)[GOODTOOLS] == _md5(b"sram")

        assert not (_held_dir(admin_user) / GOODTOOLS).exists()

    def test_names_are_looked_up_again_only_after_a_change(
        self, client, admin_user: User, platform: Platform
    ):
        assert _put(client, GOODTOOLS, b"sram") == status.HTTP_201_CREATED
        with mock.patch(
            "handler.sync.retroarch.held.adoptable", wraps=held.adoptable
        ) as adoptable:
            _manifest(client)
            _manifest(client)
            assert adoptable.call_count == 1

            assert _put(client, STATE, b"state") == status.HTTP_201_CREATED
            _manifest(client)
            assert adoptable.call_count == 2

            _add_rom(admin_user, platform, "Unrelated Game")
            _manifest(client)
            assert adoptable.call_count == 3

    def test_a_manifest_reads_the_held_tree_from_cache_until_it_changes(
        self, client, admin_user: User
    ):
        assert _put(client, GOODTOOLS, b"sram") == status.HTTP_201_CREATED
        _manifest(client)
        with mock.patch.object(
            fs_retroarch_sync_handler,
            "list_blob_files",
            wraps=fs_retroarch_sync_handler.list_blob_files,
        ) as walk:

            def held_walks() -> int:
                return sum("/held/" in call.args[0] for call in walk.call_args_list)

            assert _manifest(client)[GOODTOOLS] == _md5(b"sram")
            assert held_walks() == 0

            assert _put(client, STATE, b"state") == status.HTTP_201_CREATED
            assert _manifest(client)[STATE] == _md5(b"state")
            assert held_walks() > 0

            walked = held_walks()
            assert (
                client.delete(f"{BASE}/{GOODTOOLS}", auth=ADMIN_AUTH).status_code
                == status.HTTP_204_NO_CONTENT
            )
            assert GOODTOOLS not in _manifest(client)
            assert held_walks() > walked
