import asyncio
import base64
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from alembic import command
from alembic.config import Config
from backend.tests.identity_support import Harness
from redis.asyncio import Redis
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import IntegrityError

from devpilot.audit.models import AuditLog
from devpilot.auth.models import AuthSession, User
from devpilot.auth.passwords import hash_password
from devpilot.auth.sessions import COOKIE_NAME, digest
from devpilot.config import Settings
from devpilot.db import create_engine
from devpilot.spaces.models import Space, SpaceMember

pytestmark = pytest.mark.integration
PASSWORD = "test-schema-only-password-42"


async def test_login_cookie_hash_csrf_rotation_logout_and_expiry(harness: Harness) -> None:
    client = await harness.login("owner")
    raw = client.cookies.get(COOKIE_NAME)
    assert raw and len(raw) >= 43
    first_csrf = client.headers["X-CSRF-Token"]
    me = await client.get("/api/v1/auth/me")
    assert me.status_code == 200 and me.json()["csrf_token"] == first_csrf
    assert me.headers["cache-control"] == "no-store"
    factory = harness.app.state.session_factory
    async with factory() as session:
        stored = await session.get(AuthSession, digest(raw))
        assert stored and stored.token_hash != raw and stored.csrf_hash != first_csrf
    response = await client.post(
        "/api/v1/auth/login", json={"username": "owner", "password": PASSWORD}
    )
    assert response.status_code == 200
    assert (
        "HttpOnly" in response.headers["set-cookie"]
        and "SameSite=lax" in response.headers["set-cookie"]
    )
    assert client.cookies.get(COOKIE_NAME) != raw
    client.headers["X-CSRF-Token"] = response.json()["csrf_token"]
    async with factory() as session:
        assert await session.get(AuthSession, digest(raw)) is None
    assert (
        await client.post("/api/v1/auth/logout", headers={"X-CSRF-Token": "wrong"})
    ).status_code == 403
    assert (await client.post("/api/v1/auth/logout")).status_code == 204
    assert (await client.post("/api/v1/auth/logout")).status_code == 204
    assert (await client.get("/api/v1/auth/me")).status_code == 401
    client = await harness.login("owner")
    async with factory() as session, session.begin():
        await session.execute(
            update(AuthSession).values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
    assert (await client.get("/api/v1/auth/me")).status_code == 401


async def test_bad_credentials_and_disabled_account(harness: Harness) -> None:
    client = harness.client()
    errors = []
    for username, password in [("owner", "wrong"), ("missing", "wrong")]:
        response = await client.post(
            "/api/v1/auth/login", json={"username": username, "password": password}
        )
        assert response.status_code == 401
        errors.append(response.json()["error"]["message"])
    assert errors[0] == errors[1]
    owner = await harness.login("owner")
    async with harness.app.state.session_factory() as session, session.begin():
        await session.execute(
            update(User).where(User.id == harness.users["owner"]).values(is_active=False)
        )
    assert (await owner.get("/api/v1/spaces")).status_code == 401
    response = await client.post(
        "/api/v1/auth/login", json={"username": "owner", "password": PASSWORD}
    )
    assert response.status_code == 401 and response.json()["error"]["message"] == errors[0]


@pytest.mark.parametrize("origin", [None, "null", "https://evil.test", "http://testserver.evil"])
async def test_login_origin_rejected(harness: Harness, origin: str | None) -> None:
    client = harness.client()
    client.headers.pop("origin")
    response = await client.post(
        "/api/v1/auth/login",
        json={"username": "owner", "password": PASSWORD},
        headers={"Origin": origin} if origin else {},
    )
    assert response.status_code == 403
    assert COOKIE_NAME not in client.cookies


async def test_write_csrf_origin_and_schema_guards(harness: Harness) -> None:
    client = await harness.login("owner")
    for supplied in ("", "wrong"):
        response = await client.post(
            "/api/v1/spaces",
            json={"name": "空间"},
            headers={"X-CSRF-Token": supplied, "Idempotency-Key": str(uuid4())},
        )
        assert response.status_code == 403
    assert (
        await client.post(
            "/api/v1/spaces",
            json={"name": "空间"},
            headers={"Origin": "https://evil.test", "Idempotency-Key": str(uuid4())},
        )
    ).status_code == 403
    assert (
        await client.post(
            "/api/v1/spaces",
            json={"name": "空间"},
            headers={"Sec-Fetch-Site": "cross-site", "Idempotency-Key": str(uuid4())},
        )
    ).status_code == 403
    assert (await client.post("/api/v1/spaces", json={"name": "空间"})).status_code == 422
    assert (
        await client.post(
            "/api/v1/spaces", json={"name": "  "}, headers={"Idempotency-Key": str(uuid4())}
        )
    ).status_code == 422
    assert (await client.get("/api/v1/spaces")).json()["items"] == []


async def test_spaces_isolation_viewer_permissions_and_revocation(harness: Harness) -> None:
    owner = await harness.login("owner")
    viewer = await harness.login("viewer")
    outsider = await harness.login("outsider")
    space = await harness.space(owner)
    sid = space["id"]
    membership = await harness.add(owner, sid, "viewer", "viewer")
    assert (await viewer.get(f"/api/v1/spaces/{sid}")).status_code == 200
    assert (await viewer.get(f"/api/v1/spaces/{sid}/members")).status_code == 403
    assert (
        await viewer.patch(f"/api/v1/spaces/{sid}", json={"name": "越权", "expected_revision": 2})
    ).status_code == 403
    assert (await outsider.get(f"/api/v1/spaces/{sid}")).status_code == 404
    assert (await outsider.get("/api/v1/spaces")).json()["items"] == []
    result = await owner.delete(
        f"/api/v1/spaces/{sid}/members/{harness.users['viewer']}",
        params={"expected_revision": membership["revision"]},
    )
    assert result.status_code == 204
    assert (await viewer.get(f"/api/v1/spaces/{sid}")).status_code == 404
    assert (await viewer.get("/api/v1/spaces")).json()["items"] == []


async def test_maintainer_role_management_and_owner_protection(harness: Harness) -> None:
    owner = await harness.login("owner")
    manager = await harness.login("maintainer")
    sid = (await harness.space(owner))["id"]
    await harness.add(owner, sid, "maintainer", "maintainer")
    member = await harness.add(manager, sid, "member", "member")
    first_page = (await manager.get(f"/api/v1/spaces/{sid}/members?limit=1")).json()
    second_page = (
        await manager.get(
            f"/api/v1/spaces/{sid}/members",
            params={"limit": 1, "cursor": first_page["next_cursor"]},
        )
    ).json()
    assert first_page["items"][0]["user_id"] != second_page["items"][0]["user_id"]
    assert "password_hash" not in first_page["items"][0]
    change = await manager.patch(
        f"/api/v1/spaces/{sid}/members/{harness.users['member']}",
        json={"role": "viewer", "expected_revision": member["revision"]},
    )
    assert change.status_code == 200 and change.json()["revision"] == 2
    stale = await manager.patch(
        f"/api/v1/spaces/{sid}/members/{harness.users['member']}",
        json={"role": "member", "expected_revision": 1},
    )
    assert stale.status_code == 409
    owner_path = f"/api/v1/spaces/{sid}/members/{harness.users['owner']}"
    assert (
        await manager.patch(owner_path, json={"role": "viewer", "expected_revision": 1})
    ).status_code == 409
    assert (await owner.delete(owner_path, params={"expected_revision": 1})).status_code == 409
    assert (
        await manager.post(
            f"/api/v1/spaces/{sid}/archive",
            json={"expected_revision": 4},
            headers={"Idempotency-Key": str(uuid4())},
        )
    ).status_code == 403
    assert (
        await manager.post(
            f"/api/v1/spaces/{sid}/members",
            json={"username": "viewer", "role": "owner"},
            headers={"Idempotency-Key": str(uuid4())},
        )
    ).status_code == 422


async def test_idempotency_concurrency_conflict_pagination_and_revision(harness: Harness) -> None:
    owner = await harness.login("owner")
    key = str(uuid4())

    async def create() -> httpx.Response:
        return await owner.post(
            "/api/v1/spaces", json={"name": "重试空间"}, headers={"Idempotency-Key": key}
        )

    first, second = await asyncio.gather(create(), create())
    assert first.status_code == second.status_code == 201
    assert first.json() == second.json()
    conflict = await owner.post(
        "/api/v1/spaces", json={"name": "不同载荷"}, headers={"Idempotency-Key": key}
    )
    assert conflict.status_code == 409
    await harness.space(owner, "另一个空间")
    page = (await owner.get("/api/v1/spaces?limit=1")).json()
    next_page = (
        await owner.get("/api/v1/spaces", params={"limit": 1, "cursor": page["next_cursor"]})
    ).json()
    assert page["items"][0]["id"] != next_page["items"][0]["id"]
    assert (await owner.get("/api/v1/spaces?cursor=broken")).status_code == 400
    sid = first.json()["id"]
    response = await owner.patch(
        f"/api/v1/spaces/{sid}",
        json={"name": "更名", "default_product_version": "1.0", "expected_revision": 1},
    )
    assert response.status_code == 200
    assert (
        await owner.patch(f"/api/v1/spaces/{sid}", json={"name": "旧版本", "expected_revision": 1})
    ).status_code == 409
    async with harness.app.state.session_factory() as session:
        assert (
            await session.scalar(
                select(func.count()).select_from(AuditLog).where(AuditLog.action == "space.create")
            )
            == 2
        )


async def test_invalid_members_and_owner_targets_leave_space_unchanged(harness: Harness) -> None:
    owner = await harness.login("owner")
    sid = (await harness.space(owner))["id"]
    member = await harness.add(owner, sid, "member", "member")
    for username, status in (("missing", 404), ("member", 409)):
        response = await owner.post(
            f"/api/v1/spaces/{sid}/members",
            json={"username": username, "role": "viewer"},
            headers={"Idempotency-Key": str(uuid4())},
        )
        assert response.status_code == status
    assert (
        await owner.delete(
            f"/api/v1/spaces/{sid}/members/{harness.users['outsider']}",
            params={"expected_revision": 1},
        )
    ).status_code == 404
    for target, status in (("outsider", 404), ("owner", 400)):
        response = await owner.post(
            f"/api/v1/spaces/{sid}/transfer-owner",
            json={"target_user_id": str(harness.users[target]), "expected_revision": 2},
            headers={"Idempotency-Key": str(uuid4())},
        )
        assert response.status_code == status
    assert (await owner.get(f"/api/v1/spaces/{sid}")).json()["revision"] == 2
    assert (await owner.get(f"/api/v1/spaces/{sid}/members")).json()["items"][1][
        "user_id"
    ] == member["user_id"]
    cursor = base64.urlsafe_b64encode(
        json.dumps(["2026-10-22T00:00:00", str(uuid4())]).encode()
    ).decode()
    response = await owner.get("/api/v1/spaces", params={"cursor": cursor})
    assert response.status_code == 400 and response.json()["error"]["code"] == "INVALID_CURSOR"


async def test_action_replays_and_expired_idempotency_key(harness: Harness) -> None:
    from devpilot.idempotency import IdempotencyRecord

    owner = await harness.login("owner")
    key = str(uuid4())
    headers = {"Idempotency-Key": key}
    first = await owner.post("/api/v1/spaces", json={"name": "首次"}, headers=headers)
    async with harness.app.state.session_factory() as session, session.begin():
        await session.execute(
            update(IdempotencyRecord).values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
    second = await owner.post("/api/v1/spaces", json={"name": "到期后新操作"}, headers=headers)
    assert first.status_code == second.status_code == 201
    assert first.json()["id"] != second.json()["id"]
    sid = first.json()["id"]
    action_headers = {"Idempotency-Key": str(uuid4())}
    member_payload = {"username": "member", "role": "member"}
    added = await owner.post(
        f"/api/v1/spaces/{sid}/members", json=member_payload, headers=action_headers
    )
    replay = await owner.post(
        f"/api/v1/spaces/{sid}/members", json=member_payload, headers=action_headers
    )
    assert added.status_code == replay.status_code == 201 and added.json() == replay.json()
    transfer_headers = {"Idempotency-Key": str(uuid4())}
    transfer_payload = {"target_user_id": str(harness.users["member"]), "expected_revision": 2}
    transferred = await owner.post(
        f"/api/v1/spaces/{sid}/transfer-owner", json=transfer_payload, headers=transfer_headers
    )
    replay = await owner.post(
        f"/api/v1/spaces/{sid}/transfer-owner", json=transfer_payload, headers=transfer_headers
    )
    assert transferred.status_code == replay.status_code == 200
    assert transferred.json() == replay.json()
    new_owner = await harness.login("member")
    archive_headers = {"Idempotency-Key": str(uuid4())}
    archived = await new_owner.post(
        f"/api/v1/spaces/{sid}/archive", json={"expected_revision": 3}, headers=archive_headers
    )
    replay = await new_owner.post(
        f"/api/v1/spaces/{sid}/archive", json={"expected_revision": 3}, headers=archive_headers
    )
    assert archived.status_code == replay.status_code == 200 and archived.json() == replay.json()
    async with harness.app.state.session_factory() as session:
        for action in ("member.add", "space.transfer_owner", "space.archive"):
            assert (
                await session.scalar(
                    select(func.count()).select_from(AuditLog).where(AuditLog.action == action)
                )
                == 1
            )


async def test_successful_login_upgrades_old_password_hash(harness: Harness) -> None:
    from argon2 import PasswordHasher

    from devpilot.auth.passwords import hasher

    old_hash = PasswordHasher(time_cost=1, memory_cost=8192, parallelism=1).hash(PASSWORD)
    async with harness.app.state.session_factory() as session, session.begin():
        await session.execute(
            update(User).where(User.id == harness.users["owner"]).values(password_hash=old_hash)
        )
    client = await harness.login("owner")
    assert (await client.get("/api/v1/auth/me")).status_code == 200
    async with harness.app.state.session_factory() as session:
        user = await session.get(User, harness.users["owner"])
        assert user.password_hash != old_hash and not hasher.check_needs_rehash(user.password_hash)


async def test_concurrent_owner_transfer_exactly_one_owner_and_archived_read_only(
    harness: Harness,
) -> None:
    owner = await harness.login("owner")
    sid = (await harness.space(owner))["id"]
    await harness.add(owner, sid, "member", "member")
    await harness.add(owner, sid, "viewer", "viewer")

    async def transfer(target: str) -> httpx.Response:
        return await owner.post(
            f"/api/v1/spaces/{sid}/transfer-owner",
            json={"target_user_id": str(harness.users[target]), "expected_revision": 3},
            headers={"Idempotency-Key": str(uuid4())},
        )

    responses = await asyncio.gather(transfer("member"), transfer("viewer"))
    assert sorted(response.status_code for response in responses)[0] == 200
    assert sum(response.status_code == 200 for response in responses) == 1
    assert all(response.status_code in {200, 403, 409} for response in responses)
    async with harness.app.state.session_factory() as session:
        stored = await session.get(Space, UUID(sid))
        owners = (
            await session.scalars(
                select(SpaceMember).where(
                    SpaceMember.space_id == UUID(sid), SpaceMember.role == "owner"
                )
            )
        ).all()
        assert len(owners) == 1 and owners[0].user_id == stored.owner_id
        new_owner = next(name for name, uid in harness.users.items() if uid == stored.owner_id)
        revision = stored.revision
    client = await harness.login(new_owner)
    response = await client.post(
        f"/api/v1/spaces/{sid}/archive",
        json={"expected_revision": revision},
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 200 and response.json()["archived_at"]
    assert (
        await client.patch(
            f"/api/v1/spaces/{sid}", json={"name": "已归档", "expected_revision": revision + 1}
        )
    ).status_code == 409
    assert (
        await client.post(
            f"/api/v1/spaces/{sid}/members",
            json={"username": "outsider", "role": "member"},
            headers={"Idempotency-Key": str(uuid4())},
        )
    ).status_code == 409
    assert (await client.get(f"/api/v1/spaces/{sid}")).status_code == 200


async def test_database_constraints_prevent_zero_owner_and_mismatch(harness: Harness) -> None:
    client = await harness.login("owner")
    sid = (await harness.space(client))["id"]
    engine = harness.app.state.engine
    for sql in [
        "DELETE FROM space_members WHERE space_id = :sid",
        "UPDATE spaces SET owner_id = :other WHERE id = :sid",
        "UPDATE space_members SET user_id = :other WHERE space_id = :sid",
        "UPDATE audit_logs SET action = 'tampered' WHERE space_id = :sid",
        "DELETE FROM audit_logs WHERE space_id = :sid",
    ]:
        with pytest.raises(IntegrityError):
            async with engine.begin() as connection:
                await connection.execute(
                    text(sql), {"sid": UUID(sid), "other": harness.users["outsider"]}
                )
    assert (await client.get(f"/api/v1/spaces/{sid}")).json()["owner_id"] == str(
        harness.users["owner"]
    )


async def test_cli_create_reset_disable_revoke_sessions(harness: Harness) -> None:
    environment = os.environ.copy()
    environment["DATABASE_URL"] = harness.settings.database_url.get_secret_value()
    environment["DEVPILOT_TEST_PASSWORD"] = PASSWORD
    current_password = PASSWORD
    for action in ("create", "reset-password", "disable"):
        arguments = [sys.executable, "-m", "devpilot.cli", "account", action, "cli-user"]
        if action != "disable":
            arguments.extend(["--password-env", "DEVPILOT_TEST_PASSWORD"])
        if action != "create":
            client = await harness.login("cli-user", current_password)
        if action == "reset-password":
            environment["DEVPILOT_TEST_PASSWORD"] = "test-schema-only-replacement-password"
        result = await asyncio.to_thread(
            subprocess.run, arguments, env=environment, capture_output=True, text=True, timeout=30
        )
        assert result.returncode == 0, result.stderr
        assert PASSWORD not in result.stdout + result.stderr
        if action != "create":
            assert (await client.get("/api/v1/auth/me")).status_code == 401
        if action == "reset-password":
            current_password = environment["DEVPILOT_TEST_PASSWORD"]
            rejection = await harness.client().post(
                "/api/v1/auth/login", json={"username": "cli-user", "password": PASSWORD}
            )
            assert rejection.status_code == 401


async def test_business_mutation_rolls_back_resource_audit_and_idempotency(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from devpilot.idempotency import IdempotencyRecord

    owner = await harness.login("owner")

    def fail(*args: object, **kwargs: object) -> None:
        raise RuntimeError("injected transaction failure")

    monkeypatch.setattr("devpilot.spaces.service.record", fail)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=harness.app, raise_app_exceptions=False),
        base_url="http://testserver",
        cookies=owner.cookies,
        headers=owner.headers,
    ) as client:
        response = await client.post(
            "/api/v1/spaces", json={"name": "回滚空间"}, headers={"Idempotency-Key": str(uuid4())}
        )
        assert response.status_code == 500
    async with harness.app.state.session_factory() as session:
        for model in (Space, SpaceMember, IdempotencyRecord):
            assert await session.scalar(select(func.count()).select_from(model)) == 0
        assert (
            await session.scalar(
                select(func.count()).select_from(AuditLog).where(AuditLog.action == "space.create")
            )
            == 0
        )


async def test_login_limits_and_redis_fail_closed(harness: Harness) -> None:
    harness.app.state.settings = harness.settings.model_copy(
        update={"login_account_limit": 1, "login_ip_limit": 2}
    )
    first = await harness.login("owner")
    blocked = await first.post(
        "/api/v1/auth/login", json={"username": "owner", "password": PASSWORD}
    )
    assert blocked.status_code == 429 and blocked.json()["error"]["retryable"]
    blocked_ip = await first.post(
        "/api/v1/auth/login", json={"username": "viewer", "password": PASSWORD}
    )
    assert blocked_ip.status_code == 429
    broken = Redis.from_url("redis://127.0.0.1:1/0", socket_connect_timeout=1)
    original = harness.app.state.redis
    harness.app.state.redis = broken
    try:
        response = await first.post(
            "/api/v1/auth/login", json={"username": "viewer", "password": PASSWORD}
        )
        assert response.status_code == 503
    finally:
        harness.app.state.redis = original
        await broken.aclose()


async def test_authenticated_database_outage_returns_retryable_503(harness: Harness) -> None:
    from pydantic import SecretStr

    from devpilot.db import create_session_factory

    owner = await harness.login("owner")
    configuration = harness.settings.model_copy(
        update={
            "database_url": SecretStr("postgresql+psycopg://unavailable:private@127.0.0.1:1/absent")
        }
    )
    engine = create_engine(configuration)
    original = harness.app.state.session_factory
    harness.app.state.session_factory = create_session_factory(engine)
    try:
        response = await owner.get("/api/v1/auth/me")
        assert response.status_code == 503
        assert response.json()["error"]["retryable"]
        assert "private" not in response.text
    finally:
        harness.app.state.session_factory = original
        await engine.dispose()


async def test_migration_upgrade_preserves_existing_data_and_downgrades_in_test_schema(
    database_settings: Settings,
) -> None:
    engine = create_engine(database_settings)
    config = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
    config.attributes["database_url"] = database_settings.database_url.get_secret_value()
    try:
        async with engine.begin() as connection:
            await connection.execute(text("CREATE TABLE test_preexisting (value int)"))
            await connection.execute(text("INSERT INTO test_preexisting VALUES (42)"))
        await asyncio.to_thread(command.upgrade, config, "0001_accounts_spaces")
        from devpilot.db import create_session_factory

        owner_id, space_id = uuid4(), uuid4()
        async with create_session_factory(engine)() as session, session.begin():
            session.add(
                User(id=owner_id, username="upgrade-owner", password_hash=hash_password(PASSWORD))
            )
            await session.flush()
            session.add(Space(id=space_id, name="迁移前空间", owner_id=owner_id))
            await session.flush()
            session.add(SpaceMember(space_id=space_id, user_id=owner_id, role="owner"))
        await asyncio.to_thread(command.upgrade, config, "head")
        await asyncio.to_thread(command.upgrade, config, "head")
        async with engine.connect() as connection:
            assert await connection.scalar(text("SELECT value FROM test_preexisting")) == 42
            assert (
                await connection.scalar(select(Space.name).where(Space.id == space_id))
                == "迁移前空间"
            )
        await asyncio.to_thread(command.downgrade, config, "base")
        async with engine.connect() as connection:
            assert await connection.scalar(text("SELECT value FROM test_preexisting")) == 42
            assert await connection.scalar(text("SELECT to_regclass('users')")) is None
    finally:
        await engine.dispose()


async def test_cli_cleanup_only_expired_records_and_secure_cookie(harness: Harness) -> None:
    from devpilot.idempotency import IdempotencyRecord

    owner = await harness.login("owner")
    sid = (await harness.space(owner))["id"]
    factory = harness.app.state.session_factory
    async with factory() as session, session.begin():
        await session.execute(
            update(AuthSession).values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
        await session.execute(
            update(IdempotencyRecord).values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
    environment = os.environ.copy()
    environment["DATABASE_URL"] = harness.settings.database_url.get_secret_value()
    result = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "devpilot.cli", "cleanup"],
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(AuthSession)) == 0
        assert await session.scalar(select(func.count()).select_from(IdempotencyRecord)) == 0
        assert await session.get(Space, UUID(sid)) is not None
    harness.app.state.settings = harness.settings.model_copy(update={"cookie_secure": True})
    response = await harness.client().post(
        "/api/v1/auth/login", json={"username": "owner", "password": PASSWORD}
    )
    assert response.status_code == 200 and "; Secure" in response.headers["set-cookie"]
