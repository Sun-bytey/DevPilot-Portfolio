import asyncio
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

from fastapi import UploadFile
from pydantic import ValidationError
from sqlalchemy import func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from devpilot.audit.service import record
from devpilot.auth.dependencies import ActorContext, resolve_actor
from devpilot.config import Settings
from devpilot.errors import AppError
from devpilot.idempotency import begin_action, finish_action
from devpilot.jobs.models import TERMINAL, Job
from devpilot.jobs.service import JobSummary, enqueue_index, redispatch, version_job
from devpilot.knowledge.chunking import CHUNKER_VERSION
from devpilot.knowledge.models import Document, DocumentVersion
from devpilot.knowledge.parsing import PARSER_VERSION
from devpilot.knowledge.schemas import (
    DocumentList,
    DocumentSummary,
    UploadMetadata,
    UploadResult,
    VersionDetail,
    VersionList,
    VersionSummary,
)
from devpilot.knowledge.storage import FileStorage
from devpilot.pagination import decode_cursor, encode_cursor
from devpilot.spaces.models import Role, Space


def _manager(actor: ActorContext) -> None:
    if actor.role not in {Role.OWNER, Role.MAINTAINER}:
        raise AppError(
            "PERMISSION_DENIED", "资料上传、更新和删除需要空间管理权限。", status_code=403
        )


def _writable(space: Space) -> None:
    if space.archived_at is not None:
        raise AppError("SPACE_ARCHIVED", "空间已归档，资料只能查看。", status_code=409)


async def _document(
    session: AsyncSession,
    space_id: UUID,
    document_id: UUID,
    *,
    lock: bool = False,
    deleted: bool = False,
) -> Document:
    query = select(Document).where(Document.id == document_id, Document.space_id == space_id)
    if not deleted:
        query = query.where(Document.deleted_at.is_(None))
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    result = await session.scalar(query)
    if result is None:
        raise AppError(
            "SOURCE_UNAVAILABLE", "资料不存在、已删除或你没有访问权限。", status_code=404
        )
    return result


async def _version(session: AsyncSession, version: DocumentVersion) -> VersionSummary:
    job = await version_job(session, version.id)
    values = {
        name: getattr(version, name)
        for name in VersionSummary.model_fields
        if hasattr(version, name)
    }
    return VersionSummary(
        **values,
        job_id=job.id if job else None,
        total_chunks=job.total_chunks if job else 0,
        indexed_chunks=job.completed_chunks if job else 0,
    )


async def _summary(session: AsyncSession, document: Document) -> DocumentSummary:
    latest = (
        await session.get(DocumentVersion, document.requested_version_id)
        if document.requested_version_id
        else None
    )
    return DocumentSummary(
        id=document.id,
        space_id=document.space_id,
        title=document.title,
        revision=document.revision,
        current_version_id=document.current_version_id,
        requested_version_id=document.requested_version_id,
        next_version_no=document.next_version_no,
        created_at=document.created_at,
        latest_version=await _version(session, latest) if latest else None,
    )


async def upload_document(
    session: AsyncSession,
    actor: ActorContext,
    settings: Settings,
    file: UploadFile,
    title: str | None,
    applicable_versions: list[str],
    key: str,
    document_id: UUID | None = None,
    *,
    seed_key: str | None = None,
) -> UploadResult:
    async with session.begin():
        current, space = await resolve_actor(session, actor.user_id, actor.space_id)
        _manager(current)
        existing = await _document(session, space.id, document_id) if document_id else None
        try:
            metadata = UploadMetadata(
                title=existing.title if existing else title or "",
                applicable_versions=applicable_versions,
            )
        except ValidationError:
            raise AppError(
                "VALIDATION_ERROR", "资料标题或业务版本不符合要求。", status_code=422
            ) from None
    storage = FileStorage(settings)
    try:
        staged = await storage.stage(file)
    except OSError:
        raise AppError(
            "STORAGE_UNAVAILABLE", "上传存储暂不可用，请稍后重试。", status_code=503, retryable=True
        ) from None
    try:
        scope = f"space.{actor.space_id}.document.{document_id or 'create'}.upload"
        payload = {
            **metadata.model_dump(),
            "sha256": staged.sha256,
            "parser_version": PARSER_VERSION,
            "chunker_version": CHUNKER_VERSION,
            "embedding_profile": settings.embedding_profile,
        }
        async with session.begin():
            request_hash, stored = await begin_action(session, actor.user_id, scope, key, payload)
            current, space = await resolve_actor(session, actor.user_id, actor.space_id, lock=True)
            _manager(current)
            if stored:
                replay = UploadResult.model_validate(stored.response_body)
                await _document(session, space.id, replay.document.id)
                return replay
            _writable(space)
            is_new = document_id is None
            if is_new and seed_key is not None:
                seeded = await session.scalar(
                    select(Document).where(
                        Document.space_id == space.id,
                        Document.details["seed_key"].astext == seed_key,
                    )
                )
                if seeded is not None:
                    document_id, is_new = seeded.id, False
            if is_new:
                count = await session.scalar(
                    select(func.count())
                    .select_from(Document)
                    .where(Document.space_id == space.id, Document.deleted_at.is_(None))
                )
                if count is not None and count >= settings.max_space_documents:
                    raise AppError(
                        "DOCUMENT_LIMIT",
                        f"空间最多保存 {settings.max_space_documents} 份有效资料。",
                        status_code=409,
                    )
                document = Document(
                    id=uuid4(),
                    space_id=space.id,
                    title=metadata.title,
                    details={"seed_key": seed_key} if seed_key else {},
                )
                session.add(document)
                await session.flush()
            else:
                assert document_id is not None
                document = await _document(session, space.id, document_id, lock=True)
            reused = await session.scalar(
                select(DocumentVersion)
                .where(
                    DocumentVersion.document_id == document.id,
                    DocumentVersion.sha256 == staged.sha256,
                    DocumentVersion.parser_version == PARSER_VERSION,
                    DocumentVersion.chunker_version == CHUNKER_VERSION,
                    DocumentVersion.embedding_profile == settings.embedding_profile,
                    DocumentVersion.applicable_versions == metadata.applicable_versions,
                )
                .order_by(DocumentVersion.version_no.desc())
            )
            if reused is not None:
                reused_job = await version_job(session, reused.id)
                result = UploadResult(
                    document=await _summary(session, document),
                    version=await _version(session, reused),
                    reused=True,
                    job_id=reused_job.id if reused_job else None,
                )
            else:
                version_id = uuid4()
                try:
                    object_key = await asyncio.to_thread(
                        storage.publish, staged, space.id, document.id, version_id
                    )
                except OSError:
                    raise AppError(
                        "STORAGE_UNAVAILABLE",
                        "上传原文保存失败，请稍后重试。",
                        status_code=503,
                        retryable=True,
                    ) from None
                version = DocumentVersion(
                    id=version_id,
                    document_id=document.id,
                    version_no=document.next_version_no,
                    filename=staged.filename,
                    size_bytes=staged.size_bytes,
                    sha256=staged.sha256,
                    object_key=object_key,
                    mime=staged.mime,
                    applicable_versions=metadata.applicable_versions,
                    parser_version=PARSER_VERSION,
                    chunker_version=CHUNKER_VERSION,
                    embedding_profile=settings.embedding_profile,
                )
                session.add(version)
                await session.flush()
                document.next_version_no += 1
                document.requested_version_id = version.id
                if not is_new:
                    document.revision += 1
                record(
                    session,
                    actor_id=actor.user_id,
                    space_id=space.id,
                    action="document.upload",
                    resource_type="document_version",
                    resource_id=version.id,
                    details={
                        "document_id": str(document.id),
                        "version_no": version.version_no,
                        "sha256": version.sha256,
                    },
                )
                job = await enqueue_index(session, space.id, version.id)
                result = UploadResult(
                    document=await _summary(session, document),
                    version=await _version(session, version),
                    reused=False,
                    job_id=job.id,
                )
            finish_action(
                session,
                actor.user_id,
                scope,
                key,
                request_hash,
                result.version.id,
                result.model_dump(mode="json"),
                202,
            )
            return result
    finally:
        await asyncio.to_thread(staged.path.unlink, missing_ok=True)


async def list_documents(
    session: AsyncSession, actor: ActorContext, *, limit: int, cursor: str | None
) -> DocumentList:
    async with session.begin():
        await resolve_actor(session, actor.user_id, actor.space_id)
        query = select(Document).where(
            Document.space_id == actor.space_id, Document.deleted_at.is_(None)
        )
        if cursor:
            query = query.where(tuple_(Document.created_at, Document.id) < decode_cursor(cursor))
        rows = list(
            await session.scalars(
                query.order_by(Document.created_at.desc(), Document.id.desc()).limit(limit + 1)
            )
        )
        return DocumentList(
            items=[await _summary(session, document) for document in rows[:limit]],
            next_cursor=encode_cursor(rows[limit - 1].created_at, rows[limit - 1].id)
            if len(rows) > limit
            else None,
        )


async def get_document(
    session: AsyncSession, actor: ActorContext, document_id: UUID
) -> DocumentSummary:
    async with session.begin():
        await resolve_actor(session, actor.user_id, actor.space_id)
        return await _summary(session, await _document(session, actor.space_id, document_id))


async def list_versions(
    session: AsyncSession, actor: ActorContext, document_id: UUID, *, limit: int, cursor: int | None
) -> VersionList:
    async with session.begin():
        await resolve_actor(session, actor.user_id, actor.space_id)
        await _document(session, actor.space_id, document_id)
        query = select(DocumentVersion).where(DocumentVersion.document_id == document_id)
        if cursor is not None:
            query = query.where(DocumentVersion.version_no < cursor)
        rows = list(
            await session.scalars(
                query.order_by(DocumentVersion.version_no.desc()).limit(limit + 1)
            )
        )
        return VersionList(
            items=[await _version(session, version) for version in rows[:limit]],
            next_cursor=rows[limit - 1].version_no if len(rows) > limit else None,
        )


async def get_version(
    session: AsyncSession, actor: ActorContext, version_id: UUID
) -> VersionDetail:
    async with session.begin():
        await resolve_actor(session, actor.user_id, actor.space_id)
        version = await session.get(DocumentVersion, version_id)
        if version is None:
            raise AppError("SOURCE_UNAVAILABLE", "资料版本不存在或不可访问。", status_code=404)
        document = await _document(session, actor.space_id, version.document_id)
        return VersionDetail(
            **(await _version(session, version)).model_dump(),
            document=await _summary(session, document),
        )


async def source_file(
    session: AsyncSession, actor: ActorContext, version_id: UUID, settings: Settings
) -> tuple[Path, str, str]:
    async with session.begin():
        await resolve_actor(session, actor.user_id, actor.space_id)
        version = await session.get(DocumentVersion, version_id)
        if version is None:
            raise AppError("SOURCE_UNAVAILABLE", "资料版本不存在或不可访问。", status_code=404)
        await _document(session, actor.space_id, version.document_id)
        path = FileStorage(settings).object_path(version.object_key)
        filename, mime, checksum = version.filename, version.mime, version.sha256

    def verify() -> bool:
        import hashlib

        try:
            with path.open("rb") as stream:
                return hashlib.file_digest(stream, "sha256").hexdigest() == checksum
        except OSError:
            return False

    if not await asyncio.to_thread(verify):
        raise AppError("SOURCE_UNAVAILABLE", "资料原文缺失或校验失败。", status_code=404)
    return path, filename, mime


async def delete_document(
    session: AsyncSession, actor: ActorContext, document_id: UUID, expected_revision: int
) -> None:
    async with session.begin():
        current, space = await resolve_actor(session, actor.user_id, actor.space_id, lock=True)
        _manager(current)
        document = await _document(session, space.id, document_id, lock=True, deleted=True)
        if document.deleted_at is not None:
            return
        _writable(space)
        if document.revision != expected_revision:
            raise AppError("REVISION_CONFLICT", "资料已更新，请刷新后再确认删除。", status_code=409)
        document.deleted_at = datetime.now(UTC)
        document.current_version_id = None
        document.requested_version_id = None
        document.revision += 1
        space.corpus_revision += 1
        for version in await session.scalars(
            select(DocumentVersion).where(DocumentVersion.document_id == document.id)
        ):
            version.index_status = "discarded"
            job = await version_job(session, version.id)
            if job is not None and job.status not in TERMINAL:
                job.status = "cancelled"
                job.dispatch_generation += 1
                job.last_error = "SOURCE_DELETED"
        record(
            session,
            actor_id=current.user_id,
            space_id=space.id,
            action="document.delete",
            resource_type="document",
            resource_id=document.id,
            details={"corpus_revision": space.corpus_revision},
        )


async def get_job(session: AsyncSession, actor: ActorContext, job_id: UUID) -> JobSummary:
    async with session.begin():
        current, _ = await resolve_actor(session, actor.user_id, actor.space_id)
        _manager(current)
        job = await session.get(Job, job_id)
        if job is None or job.space_id != actor.space_id or job.kind != "document_index":
            raise AppError("SOURCE_UNAVAILABLE", "索引任务不存在或不可访问。", status_code=404)
        version = await session.get(DocumentVersion, job.resource_id)
        if version is None:
            raise AppError("SOURCE_UNAVAILABLE", "资料版本不可访问。", status_code=404)
        await _document(session, actor.space_id, version.document_id)
        return JobSummary.model_validate(job)


async def retry_index(
    session: AsyncSession, actor: ActorContext, version_id: UUID, key: str
) -> JobSummary:
    async with session.begin():
        scope = f"space.{actor.space_id}.version.{version_id}.retry-index"
        digest, stored = await begin_action(
            session, actor.user_id, scope, key, {"version_id": str(version_id)}
        )
        current, space = await resolve_actor(session, actor.user_id, actor.space_id, lock=True)
        _manager(current)
        version = await session.get(DocumentVersion, version_id)
        if version is None:
            raise AppError("SOURCE_UNAVAILABLE", "资料版本不可访问。", status_code=404)
        await _document(session, space.id, version.document_id, lock=True)
        if stored:
            return JobSummary.model_validate(stored.response_body)
        _writable(space)
        if version.index_status != "failed":
            raise AppError("INDEX_NOT_FAILED", "只有处理失败的版本可以重试。", status_code=409)
        job = await session.scalar(
            select(Job)
            .where(Job.resource_id == version_id, Job.kind == "document_index")
            .with_for_update()
        )
        if job is None:
            job = await enqueue_index(session, space.id, version_id)
        else:
            redispatch(session, job)
        version.index_status = "pending"
        version.error_code = None
        version.warnings = []
        await session.flush()
        result = JobSummary.model_validate(job)
        record(
            session,
            actor_id=actor.user_id,
            space_id=space.id,
            action="document.retry_index",
            resource_type="document_version",
            resource_id=version_id,
            details={"job_id": str(job.id)},
        )
        finish_action(
            session, actor.user_id, scope, key, digest, job.id, result.model_dump(mode="json"), 202
        )
        return result
