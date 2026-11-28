"""Verify S04 on Linux/Windows using an isolated schema and shared upload storage."""

import asyncio
import json
import secrets
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

import httpx
from alembic import command
from alembic.config import Config
from devpilot.auth.models import User
from devpilot.auth.passwords import hash_password
from devpilot.config import PROJECT_ROOT, get_settings
from devpilot.db import create_engine, create_session_factory
from devpilot.knowledge.chunking import chunk_document, tokenizer
from devpilot.knowledge.parsing import parse_document
from devpilot.knowledge.storage import FileStorage
from devpilot.main import create_app
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.engine import make_url


async def verify() -> dict:
    original = get_settings()
    schema = "s04_runtime_" + uuid4().hex
    rate_prefix = "devpilot:s04:runtime:" + schema
    engine = create_engine(original)
    root = FileStorage(original).root
    parent = root / ".acceptance"
    parent.mkdir(parents=True, exist_ok=True)
    if not parent.resolve().is_relative_to(root):
        raise RuntimeError("Acceptance upload path escaped its project root")
    uploads = tempfile.TemporaryDirectory(prefix=schema + "-", dir=parent)
    assert Path(uploads.name).resolve().is_relative_to(parent.resolve())
    settings = original.model_copy(
        update={
            "database_url": SecretStr(
                make_url(original.database_url.get_secret_value())
                .update_query_dict({"options": f"-csearch_path={schema}"})
                .render_as_string(hide_password=False)
            ),
            "upload_root": Path(uploads.name),
            "allowed_origins": "http://testserver",
            "auth_rate_prefix": rate_prefix,
            "cookie_secure": False,
        }
    )
    async with engine.begin() as connection:
        await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    checks = []
    try:
        config = Config(str(PROJECT_ROOT / "backend/alembic.ini"), stdout=sys.stderr)
        config.attributes["database_url"] = settings.database_url.get_secret_value()
        await asyncio.to_thread(command.upgrade, config, "head")
        await asyncio.to_thread(command.check, config)
        checks.append("migration_upgrade_and_model_schema_match")
        app = create_app(settings)
        password = secrets.token_urlsafe(24)
        async with app.router.lifespan_context(app):
            async with (
                create_session_factory(app.state.engine)() as session,
                session.begin(),
            ):
                session.add(
                    User(
                        username="runtime-owner", password_hash=hash_password(password)
                    )
                )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
                headers={"Origin": "http://testserver"},
            ) as client:
                assert (await client.get("/api/v1/health/ready")).status_code == 200
                login = await client.post(
                    "/api/v1/auth/login",
                    json={"username": "runtime-owner", "password": password},
                )
                assert login.status_code == 200
                client.headers["X-CSRF-Token"] = login.json()["csrf_token"]
                space = await client.post(
                    "/api/v1/spaces",
                    json={"name": "S04 isolated runtime"},
                    headers={"Idempotency-Key": str(uuid4())},
                )
                assert space.status_code == 201
                sid = space.json()["id"]
                checks.append("session_login_space_and_readiness")
                for filename, mime in [
                    ("claims-v2.1.md", "text/markdown"),
                    ("incident-runbook-v2.1.pdf", "application/pdf"),
                ]:
                    source = PROJECT_ROOT / "samples/documents" / filename
                    data = source.read_bytes()
                    response = await client.post(
                        f"/api/v1/spaces/{sid}/documents",
                        files={"file": (filename, data, mime)},
                        data={"title": filename, "applicable_versions": '["v2.1"]'},
                        headers={"Idempotency-Key": str(uuid4())},
                    )
                    assert response.status_code == 201, response.text
                    result = response.json()
                    did, vid = result["document"]["id"], result["version"]["id"]
                    assert (
                        result["job_id"] is None
                        and result["version"]["index_status"] == "pending"
                    )
                    assert result["document"]["current_version_id"] is None
                    path = f"/api/v1/spaces/{sid}/versions/{vid}/source"
                    downloaded = await client.get(path)
                    assert downloaded.content == data
                    stored = FileStorage(settings).object_path(
                        f"{sid}/{did}/{vid}/source.{source.suffix[1:]}"
                    )
                    assert stored.read_bytes() == data
                    parsed = parse_document(stored, mime)
                    chunks = chunk_document(parsed, uuid4(), uuid4(), ["v2.1"])
                    assert chunks and all(
                        len(tokenizer().encode(item.text).ids) <= 512 for item in chunks
                    )
                    if mime == "application/pdf":
                        assert any(
                            "INCIDENT-CLAIM-002" in chunk.text
                            and chunk.locator.page_start == 2
                            for chunk in chunks
                        )
                    duplicate = await client.post(
                        f"/api/v1/spaces/{sid}/documents/{did}/versions",
                        files={"file": (filename, data, mime)},
                        data={"applicable_versions": '["v2.1"]'},
                        headers={"Idempotency-Key": str(uuid4())},
                    )
                    assert (
                        duplicate.json()["reused"]
                        and duplicate.json()["version"]["id"] == vid
                    )
                    deleted = await client.delete(
                        f"/api/v1/spaces/{sid}/documents/{did}?expected_revision=1"
                    )
                    assert (
                        deleted.status_code == 204
                        and (await client.get(path)).status_code == 404
                    )
                    checks.append(
                        "upload_download_parse_chunk_reuse_delete_" + source.suffix[1:]
                    )
                assert (await client.post("/api/v1/auth/logout")).status_code == 204
                assert (await client.get("/api/v1/auth/me")).status_code == 401
                checks.append("logout_revokes_session")
            keys = [
                key async for key in app.state.redis.scan_iter(match=rate_prefix + ":*")
            ]
            if keys:
                await app.state.redis.delete(*keys)
    finally:
        async with engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await engine.dispose()
        uploads.cleanup()
    return {
        "stage": "S04",
        "passed": True,
        "platform": sys.platform,
        "checks": checks,
        "isolated_schema_removed": True,
        "isolated_shared_uploads_removed": True,
        "paid_model_calls": 0,
    }


if __name__ == "__main__":
    result = asyncio.run(
        verify(),
        loop_factory=asyncio.SelectorEventLoop
        if sys.platform == "win32"
        else asyncio.new_event_loop,
    )
    print(json.dumps(result, ensure_ascii=False))
