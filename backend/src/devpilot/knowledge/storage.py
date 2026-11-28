import asyncio
import hashlib
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from uuid import UUID, uuid4

from fastapi import HTTPException, Request, UploadFile
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from devpilot.config import PROJECT_ROOT, Settings
from devpilot.errors import AppError, error_response
from devpilot.knowledge.parsing import markdown_text, validate_pdf

_OBJECT = re.compile(r"[0-9a-f-]{36}/[0-9a-f-]{36}/[0-9a-f-]{36}/source\.(md|pdf)")


@dataclass(frozen=True)
class StagedUpload:
    path: Path
    filename: str
    mime: str
    sha256: str
    size_bytes: int


class FileStorage:
    def __init__(self, settings: Settings) -> None:
        root = settings.upload_root
        self.root = (root if root.is_absolute() else PROJECT_ROOT / root).resolve()
        self.max_bytes = settings.max_upload_mb * 1024 * 1024
        self.max_pdf_pages = settings.max_pdf_pages

    def object_path(self, key: str) -> Path:
        if not _OBJECT.fullmatch(key):
            raise AppError("SOURCE_UNAVAILABLE", "资料原文不可读取。", status_code=404)
        for part in key.split("/")[:3]:
            try:
                valid = str(UUID(part)) == part
            except ValueError:
                valid = False
            if not valid:
                raise AppError("SOURCE_UNAVAILABLE", "资料原文不可读取。", status_code=404)
        path = (self.root / key).resolve()
        if not path.is_relative_to(self.root):
            raise AppError("SOURCE_UNAVAILABLE", "资料原文不可读取。", status_code=404)
        return path

    async def stage(self, upload: UploadFile) -> StagedUpload:
        filename = PurePosixPath((upload.filename or "").replace("\\", "/")).name
        if not filename or len(filename) > 200 or any(ord(char) < 32 for char in filename):
            raise AppError("INVALID_FILENAME", "文件名无效或过长。", status_code=422)
        extension = Path(filename).suffix.lower()
        supplied = (upload.content_type or "application/octet-stream").split(";")[0].lower()
        mime = "text/markdown" if extension in {".md", ".markdown"} else "application/pdf"
        allowed = (
            {"text/markdown", "text/plain", "application/octet-stream"}
            if mime == "text/markdown"
            else {"application/pdf", "application/octet-stream"}
        )
        if extension not in {".md", ".markdown", ".pdf"} or supplied not in allowed:
            raise AppError(
                "UNSUPPORTED_FILE_TYPE", "仅支持 UTF-8 Markdown 和文本 PDF。", status_code=422
            )
        temporary = self.root / ".tmp"
        await asyncio.to_thread(temporary.mkdir, parents=True, exist_ok=True)
        if not temporary.resolve().is_relative_to(self.root):
            raise AppError(
                "STORAGE_UNAVAILABLE", "上传存储不可用。", status_code=503, retryable=True
            )
        path = temporary / (uuid4().hex + ".part")
        digest = hashlib.sha256()
        size = 0
        stream = await asyncio.to_thread(path.open, "xb")

        def write_chunk(data: bytes) -> None:
            stream.write(data)
            digest.update(data)

        try:
            while data := await upload.read(64 * 1024):
                size += len(data)
                if size > self.max_bytes:
                    raise AppError(
                        "UPLOAD_TOO_LARGE",
                        f"单文件不能超过 {self.max_bytes // 1024 // 1024} MiB。",
                        status_code=413,
                    )
                await asyncio.to_thread(write_chunk, data)
            await asyncio.to_thread(stream.close)
            if not size:
                raise AppError("EMPTY_DOCUMENT", "不能上传空文件。", status_code=422)
            if mime == "text/markdown":
                await asyncio.to_thread(lambda: markdown_text(path.read_bytes()))
            else:
                await asyncio.to_thread(validate_pdf, path, self.max_pdf_pages)
            return StagedUpload(path, filename, mime, digest.hexdigest(), size)
        except BaseException:
            await asyncio.to_thread(stream.close)
            await asyncio.to_thread(path.unlink, missing_ok=True)
            raise

    def publish(
        self, staged: StagedUpload, space_id: UUID, document_id: UUID, version_id: UUID
    ) -> str:
        extension = "md" if staged.mime == "text/markdown" else "pdf"
        key = f"{space_id}/{document_id}/{version_id}/source.{extension}"
        path = self.object_path(key)
        path.parent.mkdir(parents=True, exist_ok=False)
        os.replace(staged.path, path)
        return key

    def cleanup(
        self, referenced: set[str], *, apply: bool = False, now: float | None = None
    ) -> list[str]:
        cutoff = (time.time() if now is None else now) - 24 * 60 * 60
        candidates = []
        for path in self.root.rglob("*"):
            if not path.is_file() or not path.resolve().is_relative_to(self.root):
                continue
            key = path.relative_to(self.root).as_posix()
            generated = bool(
                _OBJECT.fullmatch(key) or re.fullmatch(r"\.tmp/[0-9a-f]{32}\.part", key)
            )
            if generated and key not in referenced and path.stat().st_mtime < cutoff:
                candidates.append(key)
                if apply:
                    path.unlink()
        return sorted(candidates)


class UploadLimitMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or scope["method"] != "POST"
            or not re.fullmatch(
                r"/api/v1/spaces/[^/]+/documents(?:/[^/]+/versions)?/?", scope["path"]
            )
        ):
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        limit = request.app.state.settings.max_upload_mb * 1024 * 1024 + 64 * 1024
        length = request.headers.get("content-length", "")
        if length.isdigit() and int(length) > limit:
            await error_response(
                request, AppError("UPLOAD_TOO_LARGE", "上传请求超过允许大小。", status_code=413)
            )(scope, receive, send)
            return
        consumed = 0

        async def limited_receive() -> Message:
            nonlocal consumed
            message = await receive()
            if message["type"] == "http.request":
                consumed += len(message.get("body", b""))
                if consumed > limit:
                    raise HTTPException(status_code=413)
            return message

        await self.app(scope, limited_receive, send)
