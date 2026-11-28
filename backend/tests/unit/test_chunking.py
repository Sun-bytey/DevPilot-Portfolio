import hashlib
import io
from pathlib import Path
from uuid import uuid4

import pytest
from pypdf import PdfReader, PdfWriter

from devpilot.errors import AppError
from devpilot.knowledge.chunking import ChunkConfig, chunk_document, tokenizer
from devpilot.knowledge.parsing import parse_document, parse_markdown, parse_pdf, validate_pdf

SAMPLES = Path(__file__).resolve().parents[3] / "samples/documents"


def test_markdown_ast_preserves_heading_code_list_and_physical_lines() -> None:
    data = (
        "# 规范\r\n\r\n## 请求\r\n\r\n1. 步骤甲\r\n2. 步骤乙\r\n\r\n"
        "```python\r\nprint('原文')\r\n```\r\n"
    )
    parsed = parse_markdown(data.encode())
    source = data.replace("\r\n", "\n")
    for block in parsed.blocks:
        locator = block.locator
        assert source[locator.char_start : locator.char_end] == block.text
        assert (
            "".join(source.splitlines(keepends=True)[locator.line_start - 1 : locator.line_end])
            == block.text
        )
    code = next(block for block in parsed.blocks if block.kind == "code")
    assert (
        code.language == "python" and code.locator.line_start == 8 and code.locator.line_end == 10
    )
    assert code.heading_path == ["规范", "请求"]
    assert sum(block.kind == "list" for block in parsed.blocks) == 2


def test_oversized_code_and_long_single_line_keep_exact_offsets_and_bge_window() -> None:
    source = (
        "# 超长来源\n\n```python\n"
        + "print('行号与代码完整关联')\n" * 300
        + "```\n\n"
        + "中文单行定位与窗口边界" * 600
    )
    did, vid = uuid4(), uuid4()
    parsed = parse_markdown(source.encode())
    chunks = chunk_document(parsed, did, vid, ["v2.1"])
    assert len(chunks) > 5
    assert [chunk.id for chunk in chunks] == [
        chunk.id for chunk in chunk_document(parsed, did, vid, ["v2.1"])
    ]
    for chunk in chunks:
        assert 0 < chunk.tokens <= 510
        assert len(tokenizer().encode(chunk.text, add_special_tokens=True).ids) <= 512
        assert chunk.sha256 == hashlib.sha256(chunk.text.encode()).hexdigest()
        assert (
            "\n".join(source[span.char_start : span.char_end] for span in chunk.source_spans)
            == chunk.text
        )
    code = [chunk for chunk in chunks if chunk.language == "python"]
    assert code[0].continued_from is None
    assert all(
        chunk.continued_from == previous.ordinal
        for previous, chunk in zip(code, code[1:], strict=False)
    )
    assert code[1].locator.char_start < code[0].locator.char_end


def test_pdf_original_page_and_paragraph_offsets_match_extracted_source() -> None:
    path = SAMPLES / "incident-runbook-v2.1.pdf"
    parsed = parse_pdf(path)
    chunks = chunk_document(parsed, uuid4(), uuid4(), ["v2.1"])
    assert {chunk.locator.page_start for chunk in chunks} == {1, 2}
    reader = PdfReader(path)
    for chunk in chunks:
        assert chunk.locator.page_start == chunk.locator.page_end
        page = (
            reader.pages[chunk.locator.page_start - 1]
            .extract_text()
            .replace("\r\n", "\n")
            .replace("\r", "\n")
        )
        assert (
            "\n".join(page[span.char_start : span.char_end] for span in chunk.source_spans)
            == chunk.text
        )
    assert any(
        "INCIDENT-CLAIM-002" in chunk.text and chunk.locator.page_start == 2 for chunk in chunks
    )


@pytest.mark.parametrize(
    "name",
    sorted(
        path.name
        for path in SAMPLES.glob("*")
        if path.suffix in {".md", ".pdf"} and path.name != "README.md"
    ),
)
def test_every_self_authored_sample_has_nonempty_located_chunks(name: str) -> None:
    path = SAMPLES / name
    parsed = parse_document(path, "application/pdf" if path.suffix == ".pdf" else "text/markdown")
    chunks = chunk_document(parsed, uuid4(), uuid4(), ["*"])
    assert chunks and all(chunk.text.strip() and chunk.source_spans for chunk in chunks)
    assert all(chunk.tokens <= 510 for chunk in chunks)


@pytest.mark.parametrize(
    "data,code",
    [
        (b"", "EMPTY_DOCUMENT"),
        (b"\xff\xfe", "INVALID_ENCODING"),
        (b"# a\x00", "INVALID_FILE_CONTENT"),
        (b"%PDF-1.7", "INVALID_FILE_CONTENT"),
        (b"[ref]: https://example.test", "EMPTY_DOCUMENT"),
    ],
)
def test_markdown_failure_is_explicit(data: bytes, code: str) -> None:
    with pytest.raises(AppError) as error:
        parse_markdown(data)
    assert error.value.code == code


def test_pdf_blank_encrypted_damaged_page_limit_and_quality_warning(tmp_path: Path) -> None:
    writer = PdfWriter()
    writer.add_blank_page(width=400, height=500)
    blank = tmp_path / "scan.pdf"
    writer.write(blank)
    with pytest.raises(AppError, match="OCR"):
        validate_pdf(blank)
    with pytest.raises(AppError) as empty:
        parse_pdf(blank)
    assert empty.value.code == "OCR_REQUIRED"
    writer.encrypt("test-only")
    encrypted = tmp_path / "encrypted.pdf"
    writer.write(encrypted)
    with pytest.raises(AppError) as locked:
        parse_pdf(encrypted)
    assert locked.value.code == "PDF_ENCRYPTED"
    damaged = tmp_path / "damaged.pdf"
    damaged.write_bytes(b"%PDF-1.7\nnot a valid PDF")
    with pytest.raises(AppError) as broken:
        parse_pdf(damaged)
    assert broken.value.code == "PDF_DAMAGED"
    with pytest.raises(AppError) as limit:
        parse_pdf(SAMPLES / "incident-runbook-v2.1.pdf", max_pages=1)
    assert limit.value.code == "PDF_PAGE_LIMIT"
    mixed = PdfWriter()
    mixed.add_blank_page(width=400, height=500)
    mixed.add_page(PdfReader(SAMPLES / "incident-runbook-v2.1.pdf").pages[1])
    buffer = io.BytesIO()
    mixed.write(buffer)
    mixed_path = tmp_path / "mixed.pdf"
    mixed_path.write_bytes(buffer.getvalue())
    parsed = parse_pdf(mixed_path)
    assert "PDF_PAGE_NO_TEXT:1" in parsed.warnings
    assert all(block.locator.page_start == 2 for block in parsed.blocks)


def test_chunk_configuration_rejects_nonprogressing_window() -> None:
    with pytest.raises(ValueError):
        ChunkConfig(target_tokens=10, overlap_tokens=10).effective()
