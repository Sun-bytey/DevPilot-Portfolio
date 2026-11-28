from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from redis.asyncio import Redis

from devpilot.auth.models import User
from devpilot.auth.passwords import hash_password
from devpilot.config import Settings
from devpilot.main import create_app

PASSWORD = "test-schema-only-password-42"


@pytest.fixture(scope="session")
def encoded_password() -> str:
    return hash_password(PASSWORD)


@dataclass
class Harness:
    app: FastAPI
    settings: Settings
    users: dict[str, UUID]
    clients: list[httpx.AsyncClient] = field(default_factory=list)

    def client(self) -> httpx.AsyncClient:
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://testserver",
            headers={"Origin": "http://testserver"},
        )
        self.clients.append(client)
        return client

    async def login(self, username: str, password: str = PASSWORD) -> httpx.AsyncClient:
        client = self.client()
        response = await client.post(
            "/api/v1/auth/login", json={"username": username, "password": password}
        )
        assert response.status_code == 200, response.text
        client.headers["X-CSRF-Token"] = response.json()["csrf_token"]
        return client

    async def space(self, owner: httpx.AsyncClient, name: str = "研发协作") -> dict:
        response = await owner.post(
            "/api/v1/spaces", json={"name": name}, headers={"Idempotency-Key": str(uuid4())}
        )
        assert response.status_code == 201, response.text
        return response.json()

    async def add(self, owner: httpx.AsyncClient, sid: str, username: str, role: str) -> dict:
        response = await owner.post(
            f"/api/v1/spaces/{sid}/members",
            json={"username": username, "role": role},
            headers={"Idempotency-Key": str(uuid4())},
        )
        assert response.status_code == 201, response.text
        return response.json()


@pytest.fixture
async def harness(
    migrated_settings: Settings, encoded_password: str, tmp_path: Path
) -> AsyncIterator[Harness]:
    settings = migrated_settings.model_copy(
        update={
            "allowed_origins": "http://testserver",
            "cookie_secure": False,
            "auth_rate_prefix": "devpilot:s02:test:" + uuid4().hex,
            "upload_root": tmp_path / "uploads",
            "execution_lock_root": tmp_path / "execution-locks",
        }
    )
    app = create_app(settings)
    users = {name: uuid4() for name in ("owner", "maintainer", "member", "viewer", "outsider")}
    async with app.router.lifespan_context(app):
        factory = app.state.session_factory
        async with factory() as session, session.begin():
            session.add_all(
                [
                    User(id=uid, username=name, password_hash=encoded_password)
                    for name, uid in users.items()
                ]
            )
        context = Harness(app, settings, users)
        try:
            yield context
        finally:
            for client in context.clients:
                await client.aclose()
            redis: Redis = app.state.redis
            keys = [key async for key in redis.scan_iter(match=settings.auth_rate_prefix + ":*")]
            if keys:
                await redis.delete(*keys)
