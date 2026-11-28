import asyncio
import io
import os
import time
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from backend.tests.identity_support import Harness
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from devpilot.audit.models import AuditLog
from devpilot.idempotency import IdempotencyRecord
from devpilot.knowledge.models import Document, DocumentVersion
from devpilot.knowledge.storage import FileStorage
from devpilot.spaces.models import Space

pytestmark = pytest.mark.integration
MD = "# 模拟规范\n\n## 接口\n\n同一请求标识返回同一结果。\n".encode()
PDF = Path(__file__).resolve().parents[3] / "samples/documents/incident-runbook-v2.1.pdf"


async def upload(
    client: httpx.AsyncClient,
    sid: str,
    *,
    data: bytes = MD,
    document_id: str | None = None,
    filename: str = "规范.md",
    mime: str = "text/markdown",
    key: str | None = None,
    versions: str = '["v2.1"]',
    title: str = "DemoShop 领取规范",
) -> httpx.Response:
    path = f"/api/v1/spaces/{sid}/documents" + (f"/{document_id}/versions" if document_id else "")
    return await client.post(
        path,
        files={"file": (filename, data, mime)},
        data={"title": title, "applicable_versions": versions},
        headers={"Idempotency-Key": key or str(uuid4())},
    )


async def test_upload_download_repeat_versions_and_pending_pointers(harness: Harness) -> None:
    owner = await harness.login("owner")
    sid = (await harness.space(owner))["id"]
    key = str(uuid4())
    first = await upload(owner, sid, key=key, filename="../../原文.md")
    assert first.status_code == 202, first.text
    result = first.json()
    did, vid = result["document"]["id"], result["version"]["id"]
    assert result["job_id"] is not None and result["version"]["index_status"] == "pending"
    assert result["version"]["filename"] == "原文.md"
    assert result["document"]["current_version_id"] is None
    assert result["document"]["requested_version_id"] == vid
    assert "object_key" not in first.text
    assert (await upload(owner, sid, key=key, filename="../../原文.md")).json() == result
    assert (await upload(owner, sid, key=key, data=MD + b"changed")).status_code == 409
    reused = await upload(owner, sid, document_id=did)
    assert reused.status_code == 202 and reused.json()["reused"]
    assert reused.json()["version"]["id"] == vid
    newer = await upload(owner, sid, document_id=did, data=MD + "\n新版本规则。".encode())
    assert newer.status_code == 202 and newer.json()["version"]["version_no"] == 2
    changed_metadata = await upload(owner, sid, document_id=did, data=MD, versions='["v1"]')
    assert changed_metadata.json()["version"]["version_no"] == 3
    source = await owner.get(f"/api/v1/spaces/{sid}/versions/{vid}/source")
    assert source.status_code == 200 and source.content == MD
    assert (
        "attachment" in source.headers["content-disposition"]
        and source.headers["cache-control"] == "no-store"
    )
    assert (await owner.get(f"/api/v1/spaces/{sid}/versions/{vid}")).json()[
        "applicable_versions"
    ] == ["v2.1"]
    async with harness.app.state.session_factory() as session:
        document = await session.get(Document, UUID(did))
        assert document.next_version_no == 4 and document.current_version_id is None
        assert await session.scalar(select(func.count()).select_from(DocumentVersion)) == 3
        assert (await session.get(Space, UUID(sid))).corpus_revision == 0
    stored = list(FileStorage(harness.app.state.settings).root.rglob("source.md"))
    assert (
        len(stored) == 3
        and not (FileStorage(harness.app.state.settings).root / "escaped.md").exists()
    )


async def test_pdf_and_metadata_validation_and_upload_limits(harness: Harness) -> None:
    owner = await harness.login("owner")
    sid = (await harness.space(owner))["id"]
    pdf = await upload(
        owner, sid, data=PDF.read_bytes(), filename="runbook.pdf", mime="application/pdf"
    )
    assert pdf.status_code == 202
    for data, filename, mime, code in [
        (b"", "empty.md", "text/plain", "EMPTY_DOCUMENT"),
        (b"\xff", "invalid.md", "text/plain", "INVALID_ENCODING"),
        (MD, "bad.exe", "text/plain", "UNSUPPORTED_FILE_TYPE"),
        (MD, "spoof.pdf", "application/pdf", "INVALID_FILE_CONTENT"),
        (MD, "type.md", "application/pdf", "UNSUPPORTED_FILE_TYPE"),
        (b"%PDF-1.7\nbroken", "damaged.pdf", "application/pdf", "PDF_DAMAGED"),
    ]:
        response = await upload(owner, sid, data=data, filename=filename, mime=mime)
        assert response.status_code == 422 and response.json()["error"]["code"] == code
    for versions in ('["*","v2"]', '"v2"', "[]", "not-json"):
        assert (await upload(owner, sid, versions=versions)).status_code == 422
    assert (await upload(owner, sid, title=" ")).status_code == 422
    harness.app.state.settings = harness.settings.model_copy(update={"max_upload_mb": 1})
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.append(PDF)
    padding = 0
    exact = b""
    for _ in range(5):
        writer.add_metadata({"/Padding": "x" * padding})
        buffer = io.BytesIO()
        writer.write(buffer)
        exact = buffer.getvalue()
        if len(exact) == 1024 * 1024:
            break
        padding += 1024 * 1024 - len(exact)
    assert len(exact) == 1024 * 1024
    response = await upload(owner, sid, data=exact, filename="boundary.pdf", mime="application/pdf")
    assert response.status_code == 202, response.text
    oversized = await upload(
        owner, sid, data=exact + b"x", filename="boundary.pdf", mime="application/pdf"
    )
    assert oversized.status_code == 413
    envelope = await owner.post(
        f"/api/v1/spaces/{sid}/documents",
        content=b"small",
        headers={"Content-Length": str(2 * 1024 * 1024)},
    )
    assert (
        envelope.status_code == 413
        and envelope.json()["error"]["request_id"] == envelope.headers["x-request-id"]
    )
    assert not list(FileStorage(harness.app.state.settings).root.glob(".tmp/*.part"))


async def test_permission_scope_download_revocation_and_soft_delete(harness: Harness) -> None:
    owner = await harness.login("owner")
    sid = (await harness.space(owner))["id"]
    await harness.add(owner, sid, "member", "member")
    viewer_member = await harness.add(owner, sid, "viewer", "viewer")
    viewer = await harness.login("viewer")
    member = await harness.login("member")
    outsider = await harness.login("outsider")
    for client in (viewer, member):
        assert (await upload(client, sid)).status_code == 403
    result = (await upload(owner, sid)).json()
    did, vid = result["document"]["id"], result["version"]["id"]
    source = f"/api/v1/spaces/{sid}/versions/{vid}/source"
    assert (await viewer.get(source)).status_code == 200
    assert (await outsider.get(source)).status_code == 404
    other_sid = (await harness.space(owner, "其他资料空间"))["id"]
    assert (await owner.get(f"/api/v1/spaces/{other_sid}/versions/{vid}/source")).status_code == 404
    assert (
        await owner.delete(
            f"/api/v1/spaces/{sid}/members/{harness.users['viewer']}",
            params={"expected_revision": viewer_member["revision"]},
        )
    ).status_code == 204
    assert (await viewer.get(source)).status_code == 404
    base = f"/api/v1/spaces/{sid}/documents/{did}"
    assert (await member.delete(base, params={"expected_revision": 1})).status_code == 403
    assert (await owner.delete(base, params={"expected_revision": 9})).status_code == 409
    assert (await owner.delete(base, params={"expected_revision": 1})).status_code == 204
    assert (await owner.delete(base, params={"expected_revision": 1})).status_code == 204
    assert (await owner.get(source)).status_code == 404
    assert (await owner.get(base)).status_code == 404
    assert (await owner.get(f"/api/v1/spaces/{sid}/documents")).json()["items"] == []
    assert (await upload(owner, sid, document_id=did)).status_code == 404
    async with harness.app.state.session_factory() as session:
        assert (await session.get(DocumentVersion, UUID(vid))).index_status == "discarded"
        document = await session.get(Document, UUID(did))
        assert (
            document.deleted_at
            and document.current_version_id is None
            and document.requested_version_id is None
        )
        assert (await session.get(Space, UUID(sid))).corpus_revision == 1


async def test_concurrent_versions_immutable_sources_and_pointer_constraints(
    harness: Harness,
) -> None:
    owner = await harness.login("owner")
    sid = (await harness.space(owner))["id"]
    result = (await upload(owner, sid)).json()
    did, vid = result["document"]["id"], result["version"]["id"]
    results = await asyncio.gather(
        *[upload(owner, sid, document_id=did, data=MD + f"版本{n}".encode()) for n in range(3)]
    )
    assert sorted(response.json()["version"]["version_no"] for response in results) == [2, 3, 4]
    identical = await asyncio.gather(
        *[upload(owner, sid, document_id=did, data=MD + "重复内容".encode()) for _ in range(2)]
    )
    assert identical[0].json()["version"]["id"] == identical[1].json()["version"]["id"]
    assert sum(not response.json()["reused"] for response in identical) == 1
    for sql in (
        "UPDATE document_versions SET sha256='tampered' WHERE id=:vid",
        "UPDATE documents SET current_version_id=:vid WHERE id=:did",
    ):
        with pytest.raises(IntegrityError):
            async with harness.app.state.engine.begin() as connection:
                await connection.execute(text(sql), {"vid": UUID(vid), "did": UUID(did)})
    other = (await upload(owner, sid, title="其他资料")).json()
    with pytest.raises(IntegrityError):
        async with harness.app.state.engine.begin() as connection:
            await connection.execute(
                text("UPDATE documents SET requested_version_id=:vid WHERE id=:did"),
                {"vid": UUID(vid), "did": UUID(other["document"]["id"])},
            )
    async with harness.app.state.session_factory() as session:
        document = await session.get(Document, UUID(did))
        assert document.next_version_no == 6 and document.current_version_id is None


async def test_database_failure_leaves_only_grace_period_orphan(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = await harness.login("owner")
    sid = (await harness.space(owner))["id"]

    def fail(*args: object, **kwargs: object) -> None:
        raise RuntimeError("injected audit failure")

    monkeypatch.setattr("devpilot.knowledge.service.record", fail)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=harness.app, raise_app_exceptions=False),
        base_url="http://testserver",
        cookies=owner.cookies,
        headers=owner.headers,
    ) as client:
        response = await upload(client, sid)
        assert response.status_code == 500
    async with harness.app.state.session_factory() as session:
        for model in (Document, DocumentVersion):
            assert await session.scalar(select(func.count()).select_from(model)) == 0
        assert (
            await session.scalar(
                select(func.count())
                .select_from(IdempotencyRecord)
                .where(IdempotencyRecord.scope.like("%document%"))
            )
            == 0
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(AuditLog)
                .where(AuditLog.action == "document.upload")
            )
            == 0
        )
    storage = FileStorage(harness.app.state.settings)
    files = list(storage.root.rglob("source.md"))
    assert len(files) == 1
    assert storage.cleanup(set(), apply=True) == []
    old = time.time() - 25 * 3600
    os.utime(files[0], (old, old))
    assert len(storage.cleanup(set())) == 1 and files[0].exists()
    key = files[0].relative_to(storage.root).as_posix()
    assert storage.cleanup({key}, apply=True) == []
    assert storage.cleanup(set(), apply=True) == [key] and not files[0].exists()


async def test_chunked_request_limit_has_structured_413(harness: Harness) -> None:
    owner = await harness.login("owner")
    sid = (await harness.space(owner))["id"]
    harness.app.state.settings = harness.settings.model_copy(update={"max_upload_mb": 1})

    async def body():
        yield (
            b'--limit-test\r\nContent-Disposition: form-data; name="file"; filename="test.md"\r\n'
            b"Content-Type: text/markdown\r\n\r\n"
        )
        for _ in range(20):
            yield b"x" * 65536
        yield b"\r\n--limit-test--\r\n"

    response = await owner.post(
        f"/api/v1/spaces/{sid}/documents",
        content=body(),
        headers={
            "Content-Type": "multipart/form-data; boundary=limit-test",
            "Idempotency-Key": str(uuid4()),
        },
    )
    assert response.status_code == 413, response.text
    assert response.json()["error"]["code"] == "UPLOAD_TOO_LARGE"
    assert response.json()["error"]["request_id"] == response.headers["x-request-id"]


async def test_pdf_scan_encryption_and_page_limit_rejected_on_upload(harness: Harness) -> None:
    from pypdf import PdfWriter

    owner = await harness.login("owner")
    sid = (await harness.space(owner))["id"]
    for mode, code in [
        ("blank", "OCR_REQUIRED"),
        ("encrypted", "PDF_ENCRYPTED"),
        ("pages", "PDF_PAGE_LIMIT"),
    ]:
        writer = PdfWriter()
        for _ in range(301 if mode == "pages" else 1):
            writer.add_blank_page(width=400, height=500)
        if mode == "encrypted":
            writer.encrypt("only-test-fixture")
        buffer = io.BytesIO()
        writer.write(buffer)
        response = await upload(
            owner, sid, data=buffer.getvalue(), filename="test.pdf", mime="application/pdf"
        )
        assert response.status_code == 422 and response.json()["error"]["code"] == code


async def test_limit_pagination_storage_failure_and_tampered_source(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = await harness.login("owner")
    sid = (await harness.space(owner))["id"]
    await harness.add(owner, sid, "maintainer", "maintainer")
    maintainer = await harness.login("maintainer")
    harness.app.state.settings = harness.settings.model_copy(update={"max_space_documents": 1})
    first = (await upload(maintainer, sid)).json()
    did, vid = first["document"]["id"], first["version"]["id"]
    assert (await upload(owner, sid)).json()["error"]["code"] == "DOCUMENT_LIMIT"
    second = (await upload(owner, sid, document_id=did, data=MD + b"new")).json()
    url = f"/api/v1/spaces/{sid}/documents/{did}/versions"
    page = (await owner.get(url, params={"limit": 1})).json()
    assert len(page["items"]) == 1 and page["next_cursor"] == 2
    older = (await owner.get(url, params={"limit": 1, "cursor": page["next_cursor"]})).json()
    assert older["items"][0]["id"] == vid and older["next_cursor"] is None
    storage = FileStorage(harness.app.state.settings)
    path = next(storage.root.rglob(f"{vid}/source.md"))
    path.write_bytes(b"tampered")
    assert (await owner.get(f"/api/v1/spaces/{sid}/versions/{vid}/source")).status_code == 404
    path.write_bytes(MD)

    def fail(*args: object) -> str:
        raise OSError("injected storage failure")

    with monkeypatch.context() as patch:
        patch.setattr(FileStorage, "publish", fail)
        response = await upload(owner, sid, document_id=did, data=MD + b"failure")
        assert response.status_code == 503
    assert len((await owner.get(url)).json()["items"]) == 2
    assert not list(storage.root.glob(".tmp/*.part"))
    assert (
        await owner.delete(
            f"/api/v1/spaces/{sid}/documents/{did}",
            params={"expected_revision": second["document"]["revision"]},
        )
    ).status_code == 204
    assert (await upload(owner, sid)).status_code == 202


async def test_new_pending_version_preserves_existing_ready_pointer_and_archive_read_only(
    harness: Harness,
) -> None:
    owner = await harness.login("owner")
    sid = (await harness.space(owner))["id"]
    key = str(uuid4())
    first = (await upload(owner, sid, key=key)).json()
    did, vid = first["document"]["id"], first["version"]["id"]
    # Seed a ready fixture solely to verify the future activation invariant.
    async with harness.app.state.engine.begin() as connection:
        await connection.execute(
            text("UPDATE document_versions SET index_status='ready' WHERE id=:vid"),
            {"vid": UUID(vid)},
        )
        await connection.execute(
            text("UPDATE documents SET current_version_id=:vid WHERE id=:did"),
            {"vid": UUID(vid), "did": UUID(did)},
        )
    new = (await upload(owner, sid, document_id=did, data=MD + b"pending")).json()
    assert new["document"]["current_version_id"] == vid
    assert new["document"]["requested_version_id"] == new["version"]["id"]
    with pytest.raises(IntegrityError):
        async with harness.app.state.engine.begin() as connection:
            await connection.execute(
                text("UPDATE document_versions SET index_status='failed' WHERE id=:vid"),
                {"vid": UUID(vid)},
            )
    async with harness.app.state.engine.begin() as connection:
        await connection.execute(
            text("UPDATE spaces SET archived_at=now() WHERE id=:sid"), {"sid": UUID(sid)}
        )
    assert (await owner.get(f"/api/v1/spaces/{sid}/versions/{vid}/source")).status_code == 200
    assert (await upload(owner, sid, key=key)).json() == first
    assert (await upload(owner, sid, document_id=did)).json()["error"]["code"] == "SPACE_ARCHIVED"
    assert (
        await owner.delete(f"/api/v1/spaces/{sid}/documents/{did}", params={"expected_revision": 2})
    ).json()["error"]["code"] == "SPACE_ARCHIVED"
