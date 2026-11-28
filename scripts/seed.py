"""Explicitly import self-authored issue samples through the issue service."""

import argparse
import asyncio
import hashlib
import io
import json
import sys
from pathlib import Path
from uuid import UUID

from devpilot.auth.dependencies import resolve_actor
from devpilot.auth.models import User
from devpilot.config import PROJECT_ROOT, get_settings
from devpilot.db import create_engine, create_session_factory, load_models
from devpilot.issues.schemas import IssueCreate
from devpilot.issues.service import create_issue
from devpilot.knowledge.service import upload_document
from fastapi import UploadFile
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from starlette.datastructures import Headers


class SeedItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str = Field(min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$")
    fields: IssueCreate


async def seed_issues(space_id: UUID, username: str, dataset: Path) -> list[str]:
    items = [
        SeedItem.model_validate(json.loads(line))
        for line in dataset.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if len({item.key for item in items}) != len(items):
        raise ValueError("样例文件含重复的稳定标识。")
    load_models()
    engine = create_engine()
    factory = create_session_factory(engine)
    try:
        async with factory() as session, session.begin():
            user = await session.scalar(
                select(User).where(
                    User.username == username.lower(), User.is_active.is_(True)
                )
            )
            if user is None:
                raise ValueError("请先创建有效账号。")
            actor, _ = await resolve_actor(session, user.id, space_id)
        numbers = []
        for item in items:
            async with factory() as session:
                result = await create_issue(
                    session,
                    actor,
                    item.fields,
                    "seed-" + item.key,
                    origin="seed",
                    seed_key=item.key,
                )
                numbers.append(result.issue_no)
        return numbers
    finally:
        await engine.dispose()


async def seed_documents(space_id: UUID, username: str) -> list[dict[str, str | None]]:
    load_models()
    settings = get_settings()
    engine = create_engine(settings)
    factory = create_session_factory(engine)
    results = []
    try:
        async with factory() as session, session.begin():
            user = await session.scalar(
                select(User).where(
                    User.username == username.lower(), User.is_active.is_(True)
                )
            )
            if user is None:
                raise ValueError("请先创建有效账号。")
            actor, _ = await resolve_actor(session, user.id, space_id)
        root = PROJECT_ROOT / "samples/documents"
        manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
        sources = {item["filename"]: item for item in manifest["sources"]}
        claims = ["claims-v1.md", "claims-v2.md", "claims-v2.1.md"]
        files = [root / name for name in claims] + sorted(
            path
            for path in root.iterdir()
            if path.name not in ["README.md", *claims]
            and path.suffix in {".md", ".pdf"}
        )
        for path in files:
            source = sources[path.name]
            group = source["source_id"].removeprefix("demoshop-")
            tag = source["product_version"]
            data = path.read_bytes()
            if hashlib.sha256(data).hexdigest() != source["sha256"]:
                raise ValueError("资料与冻结 manifest 不一致，请创建新的语料版本。")
            identity = hashlib.sha256(
                json.dumps(
                    {
                        "group": group,
                        "sha256": hashlib.sha256(data).hexdigest(),
                        "tag": tag,
                        "profile": settings.embedding_profile,
                    },
                    sort_keys=True,
                ).encode()
            ).hexdigest()
            upload = UploadFile(
                file=io.BytesIO(data),
                filename=path.name,
                headers=Headers(
                    {
                        "content-type": "application/pdf"
                        if path.suffix == ".pdf"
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
                        f"DemoShop {group}（自编语料）",
                        [tag],
                        "seed-doc-" + identity,
                        seed_key="demoshop-" + group,
                    )
                results.append(
                    {
                        "document_id": str(result.document.id),
                        "version_id": str(result.version.id),
                        "job_id": str(result.job_id) if result.job_id else None,
                    }
                )
            finally:
                await upload.close()
        return results
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--space-id", type=UUID, required=True)
    parser.add_argument("--actor-username", required=True)
    parser.add_argument(
        "--dataset", type=Path, default=PROJECT_ROOT / "samples/issues/issues.jsonl"
    )
    parser.add_argument(
        "--include-documents",
        action="store_true",
        help="同时导入自编资料并提交真实索引任务",
    )
    args = parser.parse_args()
    numbers = asyncio.run(
        seed_issues(args.space_id, args.actor_username, args.dataset),
        loop_factory=asyncio.SelectorEventLoop
        if sys.platform == "win32"
        else asyncio.new_event_loop,
    )
    result = {"origin": "seed", "issues": numbers}
    if args.include_documents:
        result["documents"] = asyncio.run(
            seed_documents(args.space_id, args.actor_username),
            loop_factory=asyncio.SelectorEventLoop
            if sys.platform == "win32"
            else asyncio.new_event_loop,
        )
    print(json.dumps(result, ensure_ascii=False))
