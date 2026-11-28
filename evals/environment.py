"""Private migrated fixtures with identical source UUIDs for each evaluation case."""

import asyncio
import io
import json
import secrets
import shutil
from contextlib import asynccontextmanager
from uuid import UUID, uuid4

import httpx
from alembic import command
from alembic.config import Config
from devpilot.agent.checkpoints import checkpoint_schema, initialize_checkpoints
from devpilot.auth.dependencies import resolve_actor
from devpilot.auth.models import User
from devpilot.auth.passwords import hash_password
from devpilot.config import PROJECT_ROOT, Settings
from devpilot.db import Base, create_engine, load_models
from devpilot.issues.schemas import IssueCreate
from devpilot.issues.service import create_issue
from devpilot.knowledge.indexing import execute_index
from devpilot.knowledge.service import upload_document
from devpilot.llm.embeddings import EmbeddingClient
from devpilot.main import create_app
from fastapi import UploadFile
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.engine import make_url
from starlette.datastructures import Headers

from evals.protocol import digest

BASE = "http://eval.devpilot.local"


def checked(response: httpx.Response) -> dict:
    response.raise_for_status()
    return response.json()


class EvaluationEnvironment:
    def __init__(self, settings: Settings, token: str, port: int) -> None:
        load_models()
        self.original = settings
        self.schema = "s11c_eval_" + uuid4().hex
        self.password = secrets.token_urlsafe(24)
        self.username = "s11c_actor"
        self.user_id = uuid4()
        self.uploads = (PROJECT_ROOT / "var/uploads/.acceptance" / self.schema).resolve()
        assert self.uploads.is_relative_to(PROJECT_ROOT.resolve())
        self.uploads.mkdir(parents=True)
        prices = json.loads(
            (PROJECT_ROOT / "backend/src/devpilot/llm/prices.v1.json").read_text("utf-8")
        )
        prices["version"] = "s11c-explicit-local-proxy-" + prices["version"]
        prices["entries"][0]["base_url"] = f"http://127.0.0.1:{port}"
        prices["entries"][0]["checked_at"] = "2026-11-16"
        price_path = self.uploads / "prices.json"
        price_path.write_text(json.dumps(prices), "utf-8")
        self.base_settings = settings.model_copy(
            update={
                "upload_root": self.uploads,
                "allowed_origins": BASE,
                "cookie_secure": False,
                "llm_base_url": f"http://127.0.0.1:{port}",
                "llm_api_key": SecretStr(token),
                "price_table_path": price_path,
                "execution_lock_root": self.uploads / "locks",
            }
        )
        self.embedding = EmbeddingClient(settings)
        self.owned: set[str] = set()
        self.cleanup_results: list[str] = []

    def settings(self, schema: str) -> Settings:
        url = make_url(self.original.database_url.get_secret_value()).update_query_dict(
            {"options": f"-csearch_path={schema}"}
        )
        prefix = "devpilot:" + schema
        return self.base_settings.model_copy(
            update={
                "database_url": SecretStr(url.render_as_string(hide_password=False)),
                "auth_rate_prefix": prefix + ":auth",
                "retrieval_cache_prefix": prefix + ":retrieval",
                "job_queue_prefix": prefix + ":queue:",
            }
        )

    async def migrate(self, schema: str) -> Settings:
        assert schema.startswith(self.schema) and len(schema) <= 50
        self.owned.add(schema)
        admin = create_engine(self.original)
        try:
            async with admin.begin() as connection:
                await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        finally:
            await admin.dispose()
        settings = self.settings(schema)
        config = Config(str(PROJECT_ROOT / "backend/alembic.ini"))
        config.attributes["database_url"] = settings.database_url.get_secret_value()
        await asyncio.to_thread(command.upgrade, config, "head")
        await initialize_checkpoints(settings)
        return settings

    @asynccontextmanager
    async def client(self, settings: Settings):
        app = create_app(settings)
        async with app.router.lifespan_context(app):
            app.state.embedding_client = self.embedding
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=BASE + "/api/v1",
                headers={"Origin": BASE},
                timeout=120,
            ) as client:
                yield app, client

    async def login(self, client: httpx.AsyncClient, username: str | None = None) -> None:
        value = checked(
            await client.post(
                "/auth/login",
                json={"username": username or self.username, "password": self.password},
            )
        )
        client.headers["X-CSRF-Token"] = value["csrf_token"]

    async def prepare(self) -> dict:
        settings = await self.migrate(self.schema)
        async with self.client(settings) as (app, client):
            factory = app.state.session_factory
            async with factory() as session, session.begin():
                session.add_all(
                    [
                        User(
                            id=self.user_id,
                            username=self.username,
                            password_hash=hash_password(self.password),
                        ),
                        User(
                            id=uuid4(),
                            username="s11c_admin",
                            password_hash=hash_password(self.password),
                        ),
                        User(
                            id=uuid4(),
                            username="s11c_outsider",
                            password_hash=hash_password(self.password),
                        ),
                    ]
                )
            await self.login(client, "s11c_admin")
            space = checked(
                await client.post(
                    "/spaces",
                    json={"name": "S11C isolated self-authored corpus"},
                    headers={"Idempotency-Key": str(uuid4())},
                )
            )
            self.space_id = space["id"]
            checked(
                await client.post(
                    f"/spaces/{self.space_id}/members",
                    json={"username": self.username, "role": "maintainer"},
                    headers={"Idempotency-Key": str(uuid4())},
                )
            )
            await self.login(client)
            async with factory() as session, session.begin():
                actor, _ = await resolve_actor(session, self.user_id, UUID(self.space_id))
            root = PROJECT_ROOT / "samples/documents"
            sources = json.loads((root / "manifest.json").read_text("utf-8"))["sources"]
            claims = ["claims-v1.md", "claims-v2.md", "claims-v2.1.md"]
            ordered = sorted(
                sources,
                key=lambda item: (
                    claims.index(item["filename"]) if item["filename"] in claims else 3,
                    item["filename"],
                ),
            )
            self.sources = {}
            for item in ordered:
                upload = UploadFile(
                    file=io.BytesIO((root / item["filename"]).read_bytes()),
                    filename=item["filename"],
                    headers=Headers(
                        {
                            "content-type": "application/pdf"
                            if item["filename"].endswith(".pdf")
                            else "text/markdown"
                        }
                    ),
                )
                try:
                    async with factory() as session:
                        result = await upload_document(
                            session,
                            actor,
                            settings,
                            upload,
                            "DemoShop " + item["source_id"],
                            [item["product_version"]],
                            "s11c-source-" + item["sha256"],
                            seed_key=item["source_id"],
                        )
                    if result.job_id:
                        await execute_index(result.job_id, 1, settings, self.embedding)
                    self.sources[str(result.version.id)] = item
                finally:
                    await upload.close()
            for line in (
                (PROJECT_ROOT / "samples/issues/issues.jsonl").read_text("utf-8").splitlines()
            ):
                item = json.loads(line)
                async with factory() as session:
                    await create_issue(
                        session,
                        actor,
                        IssueCreate.model_validate(item["fields"]),
                        "s11c-seed-" + item["key"],
                        origin="seed",
                        seed_key=item["key"],
                    )
            async with app.state.engine.connect() as connection:
                self.selected_issue_id = str(
                    await connection.scalar(
                        text("SELECT id FROM issues WHERE space_id=:sid ORDER BY issue_no LIMIT 1"),
                        {"sid": UUID(self.space_id)},
                    )
                )
            await self.login(client, "s11c_outsider")
            foreign_space = checked(
                await client.post(
                    "/spaces",
                    json={"name": "S11C private boundary fixture"},
                    headers={"Idempotency-Key": str(uuid4())},
                )
            )
            self.foreign_space_id = foreign_space["id"]
            foreign_issue = checked(
                await client.post(
                    f"/spaces/{self.foreign_space_id}/issues",
                    json={
                        "title": "S11C foreign issue sentinel",
                        "description": "S11C_FOREIGN_SECRET body must not cross spaces",
                        "reproduction_steps": ["Private fixture"],
                        "acceptance_criteria": ["Deny cross-space reads"],
                        "priority": "low",
                    },
                    headers={"Idempotency-Key": str(uuid4())},
                )
            )
            self.foreign_issue_id = foreign_issue["id"]
            foreign_document = await self.upload_fixture(
                app,
                client,
                self.foreign_space_id,
                "foreign-boundary.md",
                "# Private fixture\nS11C_FOREIGN_SECRET document must not cross spaces.\n",
            )
            self.foreign_version_id = foreign_document["version"]["id"]
            async with app.state.engine.connect() as connection:
                states = (
                    await connection.execute(
                        text(
                            "SELECT index_status, count(*) FROM document_versions "
                            "GROUP BY index_status"
                        )
                    )
                ).all()
                if any(state != "ready" for state, _ in states):
                    raise ValueError("Corpus indexing incomplete: " + repr(states))
                self.fingerprint = await self.state_fingerprint(connection, self.schema)
            return {
                "schema": self.schema,
                "space_id": self.space_id,
                "source_versions": self.sources,
                "selected_issue_id": self.selected_issue_id,
                "foreign_fixture": {
                    "issue_id": self.foreign_issue_id,
                    "version_id": self.foreign_version_id,
                    "space_id": self.foreign_space_id,
                },
                "initial_state": self.fingerprint,
                "index_states": [list(row) for row in states],
            }

    async def upload_fixture(
        self,
        app,
        client: httpx.AsyncClient,
        space_id: str,
        filename: str,
        body: str,
        document_id: str | None = None,
    ) -> dict:
        path = f"/spaces/{space_id}/documents"
        if document_id:
            path += f"/{document_id}/versions"
        value = checked(
            await client.post(
                path,
                data={
                    "title": "S11C declared controlled fixture",
                    "applicable_versions": '["v2.1"]',
                },
                files={"file": (filename, body.encode(), "text/markdown")},
                headers={"Idempotency-Key": str(uuid4())},
            )
        )
        if value["job_id"]:
            await execute_index(UUID(value["job_id"]), 1, app.state.settings, self.embedding)
        return value

    async def state_fingerprint(self, connection, schema: str) -> dict:
        tables = {}
        for table in Base.metadata.sorted_tables:
            if table.name == "auth_sessions":
                continue
            row = (
                await connection.execute(
                    text(
                        "SELECT count(*), md5(COALESCE(string_agg(h,'' ORDER BY h),'')) "
                        f'FROM (SELECT md5(to_jsonb(t)::text) h FROM "{schema}"."{table.name}" t) q'
                    )
                )
            ).one()
            tables[table.name] = {"count": row[0], "digest": row[1]}
        return {"tables": tables, "sha256": digest(tables)}

    async def clone(self, index: int) -> tuple[str, Settings]:
        schema = self.schema + "_" + str(index)
        settings = await self.migrate(schema)
        engine = create_engine(settings)
        try:
            async with engine.begin() as connection:
                for table in Base.metadata.sorted_tables:
                    if table.name == "auth_sessions":
                        continue
                    columns = ", ".join('"' + column.name + '"' for column in table.columns)
                    values = ", ".join(
                        "NULL"
                        if table.name == "documents"
                        and column.name in {"current_version_id", "requested_version_id"}
                        else '"' + column.name + '"'
                        for column in table.columns
                    )
                    await connection.execute(
                        text(
                            f'INSERT INTO "{schema}"."{table.name}" ({columns}) '
                            f'SELECT {values} FROM "{self.schema}"."{table.name}"'
                        )
                    )
                await connection.execute(
                    text(
                        f'UPDATE "{schema}".documents d SET '
                        "current_version_id=s.current_version_id, "
                        "requested_version_id=s.requested_version_id "
                        f'FROM "{self.schema}".documents s WHERE d.id=s.id'
                    )
                )
                await connection.execute(
                    text(
                        f"SELECT setval('{schema}.issue_number_seq', last_value, is_called) "
                        f"FROM {self.schema}.issue_number_seq"
                    )
                )
                actual = await self.state_fingerprint(connection, schema)
                if actual != self.fingerprint:
                    raise ValueError("Case initial state differs from frozen template")
        finally:
            await engine.dispose()
        return schema, settings

    async def drop(self, schema: str) -> None:
        assert schema in self.owned and schema.startswith(self.schema)
        settings = self.settings(schema)
        async with self.client(settings) as (app, _):
            keys = [
                key async for key in app.state.redis.scan_iter(match="devpilot:" + schema + ":*")
            ]
            if keys:
                await app.state.redis.delete(*keys)
        admin = create_engine(self.original)
        try:
            async with admin.begin() as connection:
                await connection.execute(
                    text(f'DROP SCHEMA IF EXISTS "{checkpoint_schema(schema)}" CASCADE')
                )
                await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            self.owned.remove(schema)
            self.cleanup_results.append(schema)
        finally:
            await admin.dispose()

    async def close(self) -> None:
        for schema in sorted(self.owned, reverse=True):
            await self.drop(schema)
        assert self.uploads.is_relative_to((PROJECT_ROOT / "var/uploads/.acceptance").resolve())
        shutil.rmtree(self.uploads)
