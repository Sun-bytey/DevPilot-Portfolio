import json
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, File, Form, Query, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import ValidationError

from devpilot.auth.dependencies import ActorDep, KeyDep, SessionDep
from devpilot.errors import AppError
from devpilot.jobs.service import JobSummary
from devpilot.knowledge import service
from devpilot.knowledge.schemas import (
    DocumentList,
    DocumentSummary,
    UploadMetadata,
    UploadResult,
    VersionDetail,
    VersionList,
)

router = APIRouter(prefix="/spaces/{space_id}", tags=["knowledge"])
PageSize = Annotated[int, Query(ge=1, le=100)]
Cursor = Annotated[str | None, Query(max_length=256)]


def _versions(value: str) -> list[str]:
    try:
        result = UploadMetadata(title="validation", applicable_versions=json.loads(value))
    except (json.JSONDecodeError, ValidationError):
        raise AppError(
            "VALIDATION_ERROR",
            '业务版本必须是有效字符串列表；通用版本使用 ["*"]。',
            status_code=422,
        ) from None
    return result.applicable_versions


@router.get("/documents", response_model=DocumentList)
async def list_route(
    actor: ActorDep, session: SessionDep, limit: PageSize = 20, cursor: Cursor = None
) -> DocumentList:
    return await service.list_documents(session, actor, limit=limit, cursor=cursor)


@router.post("/documents", response_model=UploadResult, status_code=202)
async def upload_route(
    request: Request,
    actor: ActorDep,
    session: SessionDep,
    key: KeyDep,
    file: Annotated[UploadFile, File()],
    title: Annotated[str, Form(min_length=1, max_length=200)],
    applicable_versions: Annotated[str, Form(max_length=4096)] = '["*"]',
) -> UploadResult:
    return await service.upload_document(
        session, actor, request.app.state.settings, file, title, _versions(applicable_versions), key
    )


@router.get("/documents/{document_id}", response_model=DocumentSummary)
async def detail_route(document_id: UUID, actor: ActorDep, session: SessionDep) -> DocumentSummary:
    return await service.get_document(session, actor, document_id)


@router.delete("/documents/{document_id}", status_code=204)
async def delete_route(
    document_id: UUID,
    actor: ActorDep,
    session: SessionDep,
    expected_revision: Annotated[int, Query(ge=1)],
) -> None:
    await service.delete_document(session, actor, document_id, expected_revision)


@router.get("/documents/{document_id}/versions", response_model=VersionList)
async def versions_route(
    document_id: UUID,
    actor: ActorDep,
    session: SessionDep,
    limit: PageSize = 20,
    cursor: Annotated[int | None, Query(ge=1)] = None,
) -> VersionList:
    return await service.list_versions(session, actor, document_id, limit=limit, cursor=cursor)


@router.post("/documents/{document_id}/versions", response_model=UploadResult, status_code=202)
async def upload_version_route(
    document_id: UUID,
    request: Request,
    actor: ActorDep,
    session: SessionDep,
    key: KeyDep,
    file: Annotated[UploadFile, File()],
    applicable_versions: Annotated[str, Form(max_length=4096)] = '["*"]',
) -> UploadResult:
    return await service.upload_document(
        session,
        actor,
        request.app.state.settings,
        file,
        None,
        _versions(applicable_versions),
        key,
        document_id,
    )


@router.get("/versions/{version_id}", response_model=VersionDetail)
async def version_route(version_id: UUID, actor: ActorDep, session: SessionDep) -> VersionDetail:
    return await service.get_version(session, actor, version_id)


@router.get("/versions/{version_id}/source", response_class=FileResponse)
async def source_route(
    version_id: UUID, request: Request, actor: ActorDep, session: SessionDep
) -> FileResponse:
    path, filename, mime = await service.source_file(
        session, actor, version_id, request.app.state.settings
    )
    return FileResponse(
        path,
        filename=filename,
        media_type=mime,
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox",
        },
    )


@router.get("/jobs/{job_id}", response_model=JobSummary)
async def job_route(job_id: UUID, actor: ActorDep, session: SessionDep) -> JobSummary:
    return await service.get_job(session, actor, job_id)


@router.post("/versions/{version_id}/retry-index", response_model=JobSummary, status_code=202)
async def retry_route(
    version_id: UUID, actor: ActorDep, session: SessionDep, key: KeyDep
) -> JobSummary:
    return await service.retry_index(session, actor, version_id, key)
