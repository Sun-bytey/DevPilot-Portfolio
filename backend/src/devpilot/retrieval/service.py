import asyncio
import hashlib
import json
import math
from time import perf_counter
from typing import Any
from uuid import UUID

from redis.asyncio import Redis
from sqlalchemy import Float, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import defer

from devpilot.auth.dependencies import ActorContext, resolve_actor
from devpilot.config import Settings
from devpilot.errors import AppError
from devpilot.knowledge.models import Chunk, Document, DocumentVersion, EmbeddingVector
from devpilot.llm.embeddings import EmbeddingClient
from devpilot.llm.ledger import recorded_query_embedding
from devpilot.retrieval.bm25 import cache
from devpilot.retrieval.fusion import reciprocal_rank_fusion
from devpilot.retrieval.schemas import SearchHit, SearchInput, SearchResult
from devpilot.retrieval.tokenization import TOKENIZER_VERSION, tokenize

Factory = async_sessionmaker[AsyncSession]


def digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


async def build_manifest(
    session: AsyncSession,
    actor: ActorContext,
    product_version: str | None,
) -> dict[str, Any]:
    _, space = await resolve_actor(session, actor.user_id, actor.space_id)
    selected = product_version if product_version is not None else space.default_product_version
    if selected is None:
        current_rows = (
            await session.execute(
                select(Document.id, DocumentVersion)
                .join(DocumentVersion, Document.current_version_id == DocumentVersion.id)
                .where(
                    Document.space_id == space.id,
                    Document.deleted_at.is_(None),
                    DocumentVersion.index_status == "ready",
                )
            )
        ).all()
        versions = sorted(str(version.id) for _, version in current_rows)
    else:
        matching_rows = (
            await session.execute(
                select(Document.id, Document.current_version_id, DocumentVersion)
                .join(DocumentVersion, DocumentVersion.document_id == Document.id)
                .where(
                    Document.space_id == space.id,
                    Document.deleted_at.is_(None),
                    DocumentVersion.index_status == "ready",
                    or_(
                        DocumentVersion.id == Document.current_version_id,
                        DocumentVersion.applicable_versions.contains([selected]),
                        DocumentVersion.applicable_versions.contains(["*"]),
                    ),
                )
            )
        ).all()
        current_ids: dict[UUID, UUID | None] = {}
        grouped: dict[UUID, list[DocumentVersion]] = {}
        for document_id, current_id, version in matching_rows:
            current_ids[document_id] = current_id
            grouped.setdefault(document_id, []).append(version)
        versions = []
        for document_id, candidates in grouped.items():
            matching = [
                version
                for version in candidates
                if "*" in version.applicable_versions or selected in version.applicable_versions
            ]
            if not matching:
                continue
            current = next(
                (version for version in matching if version.id == current_ids[document_id]),
                None,
            )
            chosen = current or max(matching, key=lambda version: version.version_no)
            versions.append(str(chosen.id))
        versions.sort()
    value = {
        "space_id": str(space.id),
        "product_version": selected,
        "version_ids": versions,
        "corpus_revision": space.corpus_revision,
        "embedding_profile": space.active_embedding_profile,
    }
    return {**value, "hash": digest(value)}


async def visible_chunks(
    session: AsyncSession,
    actor: ActorContext,
    manifest: dict[str, Any],
    chunk_ids: list[UUID] | None = None,
) -> list[tuple[Chunk, Document, DocumentVersion]]:
    await resolve_actor(session, actor.user_id, actor.space_id)
    if manifest.get("space_id") != str(actor.space_id):
        raise AppError("INVALID_MANIFEST", "资料版本清单不属于当前空间。")
    ids = [UUID(value) for value in manifest["version_ids"]]
    if not ids:
        return []
    statement = (
        select(Chunk, Document, DocumentVersion)
        .options(defer(Chunk.embedding))
        .join(DocumentVersion, Chunk.version_id == DocumentVersion.id)
        .join(Document, DocumentVersion.document_id == Document.id)
        .where(
            Chunk.space_id == actor.space_id,
            Document.space_id == actor.space_id,
            Document.deleted_at.is_(None),
            Chunk.version_id.in_(ids),
            DocumentVersion.index_status == "ready",
            Chunk.embedding_profile == manifest["embedding_profile"],
        )
        .order_by(Chunk.id)
    )
    if chunk_ids is not None:
        statement = statement.where(Chunk.id.in_(chunk_ids))
    rows = (await session.execute(statement)).all()
    return [(chunk, document, version) for chunk, document, version in rows]


def hit(chunk: Chunk, document: Document, version: DocumentVersion, score: float) -> SearchHit:
    if digest_text(chunk.text) != chunk.text_hash or not chunk.source_spans:
        raise AppError("SOURCE_UNAVAILABLE", "资料片段完整性检查失败。", status_code=404)
    return SearchHit(
        chunk_id=chunk.id,
        document_id=document.id,
        version_id=version.id,
        title=document.title,
        version_no=version.version_no,
        applicable_versions=version.applicable_versions,
        heading_path=chunk.heading_path,
        locator=chunk.locator,
        source_spans=chunk.source_spans,
        excerpt=chunk.text,
        content_hash=chunk.text_hash,
        score=score,
        tokens=chunk.tokens,
    )


def digest_text(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


async def _cached(redis: Redis | None, key: str) -> Any:
    if redis is not None:
        try:
            value = await redis.get(key)
            return json.loads(value) if value else None
        except Exception:
            pass
    return None


async def _store(redis: Redis | None, key: str, value: Any) -> None:
    if redis is not None:
        try:
            await redis.set(key, json.dumps(value), ex=600)
        except Exception:
            pass


async def retrieve(
    factory: Factory,
    actor: ActorContext,
    data: SearchInput,
    settings: Settings,
    embedding: EmbeddingClient,
    redis: Redis | None = None,
    manifest: dict[str, Any] | None = None,
    *,
    run_id: UUID | None = None,
    job_id: UUID | None = None,
) -> SearchResult:
    started = perf_counter()
    async with factory() as session, session.begin():
        current, _ = await resolve_actor(session, actor.user_id, actor.space_id)
        scope = (
            manifest
            if manifest is not None
            else await build_manifest(session, current, data.product_version)
        )
        rows = await visible_chunks(session, current, scope)
    if not rows:
        return SearchResult(hits=[], manifest=scope, duration_ms=(perf_counter() - started) * 1000)
    if scope["embedding_profile"] != settings.embedding_profile:
        raise AppError("EMBEDDING_PROFILE_MISMATCH", "空间与查询向量配置不一致。")
    missing = [
        (chunk.id, chunk.text)
        for chunk, _, _ in rows
        if chunk.tokens_json is None or chunk.tokenizer_version != TOKENIZER_VERSION
    ]
    if missing:
        tokens = await asyncio.to_thread(lambda: [(cid, tokenize(body)) for cid, body in missing])
        async with factory() as session, session.begin():
            for cid, words in tokens:
                stored = await session.get(Chunk, cid)
                if stored is not None:
                    stored.tokens_json, stored.tokenizer_version = words, TOKENIZER_VERSION
        by_id = dict(tokens)
        for chunk, _, _ in rows:
            if chunk.id in by_id:
                chunk.tokens_json = by_id[chunk.id]
    key = settings.retrieval_cache_prefix + digest(
        {
            "user": str(current.user_id),
            "space": str(current.space_id),
            "acl": current.acl_revision,
            "manifest": scope["hash"],
            "query": digest_text(data.query),
            "profile": settings.embedding_profile,
            "config": data.config.model_dump(),
            "tokenizer": TOKENIZER_VERSION,
        }
    )
    known = {str(chunk.id): (chunk, document, version) for chunk, document, version in rows}
    ranking = await _cached(redis, key + ":ids")
    cached = isinstance(ranking, list) and all(
        isinstance(item, list)
        and len(item) == 2
        and item[0] in known
        and isinstance(item[1], (float, int))
        and math.isfinite(item[1])
        for item in ranking
    )
    if not cached:
        vector = await _cached(redis, key + ":query")
        if not (
            isinstance(vector, list)
            and len(vector) == 512
            and all(isinstance(v, (float, int)) and math.isfinite(v) for v in vector)
        ):
            result = await recorded_query_embedding(
                factory, settings, embedding, data.query, run_id, job_id
            )
            if (
                result.profile != settings.embedding_profile
                or result.dimension != 512
                or len(result.vectors) != 1
                or len(result.vectors[0]) != 512
                or any(not math.isfinite(value) for value in result.vectors[0])
            ):
                raise AppError("EMBEDDING_PROFILE_MISMATCH", "查询向量配置不一致。")
            vector = result.vectors[0]
            await _store(redis, key + ":query", vector)
        async with factory() as session, session.begin():
            await resolve_actor(session, actor.user_id, actor.space_id)
            distance = Chunk.embedding.op("OPERATOR(public.<=>)", return_type=Float)(
                cast(vector, EmbeddingVector(512))
            )
            candidates = list(
                await session.execute(
                    select(Chunk.id, distance)
                    .where(Chunk.id.in_([item[0].id for item in rows]))
                    .order_by(distance, Chunk.id)
                    .limit(20)
                )
            )
        vectors = [str(cid) for cid, _ in candidates]
        if data.config.mode == "vector":
            ranking = [(cid, 1 / rank) for rank, cid in enumerate(vectors, 1)]
        else:
            lexical = await asyncio.to_thread(
                cache.rank,
                digest(
                    {
                        "space": str(actor.space_id),
                        "manifest": scope["hash"],
                        "tokenizer": TOKENIZER_VERSION,
                        "visible_ids": list(known),
                    }
                ),
                list(known),
                [chunk.tokens_json or [] for chunk, _, _ in rows],
                tokenize(data.query),
                settings.bm25_cache_entries,
                settings.bm25_cache_mb * 1024 * 1024,
            )
            ranking = reciprocal_rank_fusion([vectors, lexical])
        await _store(redis, key + ":ids", ranking)
    async with factory() as session, session.begin():
        fresh = {
            str(chunk.id): (chunk, document, version)
            for chunk, document, version in await visible_chunks(session, actor, scope)
        }
        results = [hit(*fresh[cid], float(score)) for cid, score in ranking if cid in fresh]
    return SearchResult(
        hits=results,
        manifest=scope,
        cache_hit=cached,
        duration_ms=(perf_counter() - started) * 1000,
    )


def select_context(result: SearchResult, data: SearchInput) -> SearchResult:
    selected: list[SearchHit] = []
    count: dict[UUID, int] = {}
    used = 0
    for item in result.hits:
        if count.get(item.document_id, 0) >= 3 or used + item.tokens > data.config.context_tokens:
            continue
        selected.append(item)
        count[item.document_id] = count.get(item.document_id, 0) + 1
        used += item.tokens
        if len(selected) == data.config.top_k:
            break
    return result.model_copy(update={"hits": selected})


async def revalidate(factory: Factory, actor: ActorContext, result: SearchResult) -> SearchResult:
    async with factory() as session, session.begin():
        rows = await visible_chunks(
            session, actor, result.manifest, [item.chunk_id for item in result.hits]
        )
        visible = {chunk.id: (chunk, document, version) for chunk, document, version in rows}
        hits = [
            hit(*visible[item.chunk_id], item.score)
            for item in result.hits
            if item.chunk_id in visible
        ]
    return result.model_copy(update={"hits": hits})
