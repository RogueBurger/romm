"""SYNC_RETROARCH_BASIC_AUTH_CACHE: a verified Basic-auth login on the RetroArch
Cloud Sync routes skips bcrypt for a few minutes, and nothing else changes."""

from base64 import b64encode
from collections.abc import Iterator
from typing import Any

import pytest
from starlette.datastructures import Headers
from starlette.requests import HTTPConnection

from handler.auth import hybrid_auth
from handler.auth.base_handler import auth_handler
from handler.auth.hybrid_auth import HybridAuthBackend
from handler.database import db_user_handler
from models.user import Role, User

SYNC_PATH = "/api/sync/retroarch/manifest.server"
PASSWORD = "test_editor_password"


class _Connection(HTTPConnection):
    def __init__(self, path: str, password: str) -> None:
        token = b64encode(f"test_editor:{password}".encode()).decode()
        self.scope: dict[str, Any] = {"session": {}, "path": path}
        self._headers = Headers({"Authorization": f"Basic {token}"})


@pytest.fixture(autouse=True)
def _empty_cache() -> Iterator[None]:
    hybrid_auth._verified_logins.clear()
    yield
    hybrid_auth._verified_logins.clear()


@pytest.fixture
def cache_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hybrid_auth, "SYNC_RETROARCH_BASIC_AUTH_CACHE", True)


@pytest.fixture
def checks(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every password bcrypt is asked to check."""
    checked: list[str] = []
    verify_password = auth_handler.verify_password

    def recording(plain_password: str, hashed_password: str | None) -> bool:
        checked.append(plain_password)
        return verify_password(plain_password, hashed_password)

    monkeypatch.setattr(auth_handler, "verify_password", recording)
    return checked


async def _login(
    path: str = SYNC_PATH, password: str = PASSWORD
) -> tuple[Any, User] | None:
    return await HybridAuthBackend().authenticate(_Connection(path, password))


async def test_flag_off_checks_the_password_every_time(
    editor_user: User, checks: list[str]
):
    assert await _login() is not None
    assert await _login() is not None

    assert checks == [PASSWORD, PASSWORD]
    assert not hybrid_auth._verified_logins


@pytest.mark.usefixtures("cache_on")
class TestCacheOn:
    async def test_a_repeat_sync_login_skips_bcrypt(
        self, editor_user: User, checks: list[str]
    ):
        first = await _login()
        second = await _login()

        assert first is not None and second is not None
        assert second[1].id == editor_user.id
        assert second[0].scopes == first[0].scopes
        assert checks == [PASSWORD]

    async def test_other_routes_check_the_password_every_time(
        self, editor_user: User, checks: list[str]
    ):
        assert await _login("/api/roms") is not None
        assert await _login("/api/roms") is not None
        assert await _login("/api/sync/retroarchive") is not None

        assert checks == [PASSWORD] * 3
        assert not hybrid_auth._verified_logins

    async def test_a_wrong_password_is_refused_and_never_cached(
        self, editor_user: User, checks: list[str]
    ):
        assert await _login() is not None

        assert await _login(password="wrong") is None
        assert await _login(password="wrong") is None

        assert checks == [PASSWORD, "wrong", "wrong"]
        assert len(hybrid_auth._verified_logins) == 1

    async def test_a_disabled_user_is_refused_at_once(self, editor_user: User):
        assert await _login() is not None

        db_user_handler.update_user(editor_user.id, {"enabled": False})

        assert await _login() is None

    async def test_a_changed_password_refuses_the_old_one_at_once(
        self, editor_user: User, checks: list[str]
    ):
        assert await _login() is not None

        db_user_handler.update_user(
            editor_user.id,
            {"hashed_password": auth_handler.get_password_hash("new password")},
        )

        assert await _login() is None
        assert await _login(password="new password") is not None
        assert checks == [PASSWORD, PASSWORD, "new password"]

    async def test_role_and_scopes_come_from_the_current_row(self, editor_user: User):
        assert await _login() is not None

        db_user_handler.update_user(editor_user.id, {"role": Role.ADMIN})
        result = await _login()

        assert result is not None
        current = db_user_handler.get_user(editor_user.id)
        assert current is not None
        assert result[1].role == Role.ADMIN
        assert set(result[0].scopes) == set(current.oauth_scopes)

    async def test_an_expired_login_is_checked_again(
        self, editor_user: User, checks: list[str], monkeypatch: pytest.MonkeyPatch
    ):
        clock = [1000.0]
        monkeypatch.setattr(hybrid_auth.time, "monotonic", lambda: clock[0])
        assert await _login() is not None

        clock[0] += hybrid_auth.BASIC_AUTH_CACHE_SECONDS - 1
        assert await _login() is not None
        clock[0] += 2
        assert await _login() is not None

        assert checks == [PASSWORD, PASSWORD]

    async def test_the_password_is_never_kept(self, editor_user: User):
        assert await _login() is not None

        (digest,) = hybrid_auth._verified_logins
        assert PASSWORD.encode() not in digest
        assert len(digest) == 32
