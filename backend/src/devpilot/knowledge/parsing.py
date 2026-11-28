import re
from pathlib import Path
from typing import Literal

from markdown_it import MarkdownIt
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from devpilot.errors import AppError
from devpilot.knowledge.schemas import Locator, ParsedBlock, ParsedDocument

PARSER_VERSION = "md-ast-pdf-physical-v1"
MAX_TEXT_CHARACTERS = 1_000_000


def markdown_text(data: bytes) -> str:
    try:
        text = data.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    except UnicodeDecodeError:
        raise AppError(
            "INVALID_ENCODING", "Markdown 必须使用 UTF-8 编码。", status_code=422
        ) from None
    if "\x00" in text or data.startswith(b"%PDF-"):
        raise AppError("INVALID_FILE_CONTENT", "文件内容与 Markdown 类型不符。", status_code=422)
    if not text.strip():
        raise AppError("EMPTY_DOCUMENT", "文档没有可解析内容。", status_code=422)
    if len(text) > MAX_TEXT_CHARACTERS:
        raise AppError("TEXT_LIMIT_EXCEEDED", "文档文本超过解析上限。", status_code=422)
    return text


def parse_markdown(data: bytes) -> ParsedDocument:
    source = markdown_text(data)
    lines = source.splitlines(keepends=True)
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))
    tokens = MarkdownIt("commonmark").parse(source)
    headings: list[tuple[int, str]] = []
    blocks = []
    list_depth = 0
    for index, token in enumerate(tokens):
        if token.type in {"bullet_list_open", "ordered_list_open"}:
            list_depth += 1
        elif token.type in {"bullet_list_close", "ordered_list_close"}:
            list_depth -= 1
        if token.map is None or token.type not in {
            "heading_open",
            "paragraph_open",
            "fence",
            "code_block",
            "html_block",
        }:
            continue
        first, end = token.map
        if token.type == "heading_open":
            level = int(token.tag[1:])
            while headings and headings[-1][0] >= level:
                headings.pop()
            headings.append((level, tokens[index + 1].content))
        kind: Literal["heading", "paragraph", "code", "html", "list"] = (
            "heading"
            if token.type == "heading_open"
            else "code"
            if token.type in {"fence", "code_block"}
            else "html"
            if token.type == "html_block"
            else "list"
            if list_depth
            else "paragraph"
        )
        text = "".join(lines[first:end])
        if not text.strip():
            continue
        blocks.append(
            ParsedBlock(
                kind=kind,
                text=text,
                heading_path=[name for _, name in headings],
                locator=Locator(
                    kind="markdown",
                    line_start=first + 1,
                    line_end=end,
                    char_start=offsets[first],
                    char_end=offsets[end],
                ),
                language=token.info.split()[0][:64] if token.info.strip() else None,
            )
        )
    if not blocks:
        raise AppError("EMPTY_DOCUMENT", "Markdown 没有可见的可解析内容。", status_code=422)
    return ParsedDocument(blocks=blocks, warnings=[], parser_version=PARSER_VERSION)


def pdf_reader(path: Path, max_pages: int) -> PdfReader:
    try:
        reader = PdfReader(path, strict=True)
        if reader.is_encrypted:
            raise AppError(
                "PDF_ENCRYPTED", "暂不支持加密 PDF，请提供未加密的文本 PDF。", status_code=422
            )
        if not reader.pages:
            raise AppError("EMPTY_DOCUMENT", "PDF 没有页面。", status_code=422)
        if len(reader.pages) > max_pages:
            raise AppError("PDF_PAGE_LIMIT", f"PDF 最多支持 {max_pages} 页。", status_code=422)
        return reader
    except (PdfReadError, ValueError, TypeError, KeyError, RecursionError, OSError):
        raise AppError("PDF_DAMAGED", "PDF 损坏或结构不可读取。", status_code=422) from None


def validate_pdf(path: Path, max_pages: int = 300) -> None:
    try:
        with path.open("rb") as stream:
            if stream.read(5) != b"%PDF-":
                raise AppError("INVALID_FILE_CONTENT", "文件内容不是 PDF。", status_code=422)
        reader = pdf_reader(path, max_pages)
        for page in reader.pages:
            if (page.extract_text() or "").strip():
                return
        raise AppError("OCR_REQUIRED", "PDF 没有可提取文本，需要先执行 OCR。", status_code=422)
    except (PdfReadError, ValueError, TypeError, KeyError, RecursionError):
        raise AppError("PDF_DAMAGED", "PDF 内容无法解析。", status_code=422) from None


def parse_pdf(path: Path, max_pages: int = 300) -> ParsedDocument:
    blocks = []
    warnings = []
    total = 0
    try:
        reader = pdf_reader(path, max_pages)
        for page_no, page in enumerate(reader.pages, 1):
            text = (page.extract_text() or "").replace("\r\n", "\n").replace("\r", "\n")
            total += len(text)
            if total > MAX_TEXT_CHARACTERS:
                raise AppError("TEXT_LIMIT_EXCEEDED", "PDF 文本超过解析上限。", status_code=422)
            if not text.strip():
                warnings.append(f"PDF_PAGE_NO_TEXT:{page_no}")
                continue
            if len(text.strip()) < 20 or "\ufffd" in text:
                warnings.append(f"PDF_PAGE_LOW_QUALITY:{page_no}")
            paragraphs = list(re.finditer(r"\S[\s\S]*?(?=\n[ \t]*\n|\Z)", text))
            for paragraph_no, match in enumerate(paragraphs, 1):
                start, end = match.span()
                raw = text[start:end]
                blocks.append(
                    ParsedBlock(
                        kind="pdf_paragraph",
                        text=raw,
                        heading_path=[],
                        locator=Locator(
                            kind="pdf",
                            page_start=page_no,
                            page_end=page_no,
                            paragraph_start=paragraph_no,
                            paragraph_end=paragraph_no,
                            char_start=start,
                            char_end=end,
                        ),
                    )
                )
    except (PdfReadError, ValueError, TypeError, KeyError, RecursionError):
        raise AppError("PDF_DAMAGED", "PDF 内容无法解析。", status_code=422) from None
    if not blocks:
        raise AppError("OCR_REQUIRED", "PDF 没有可提取文本，需要先执行 OCR。", status_code=422)
    return ParsedDocument(blocks=blocks, warnings=warnings, parser_version=PARSER_VERSION)


def parse_document(path: Path, mime: str, max_pages: int = 300) -> ParsedDocument:
    if mime == "text/markdown":
        return parse_markdown(path.read_bytes())
    if mime == "application/pdf":
        return parse_pdf(path, max_pages)
    raise AppError("UNSUPPORTED_FILE_TYPE", "仅支持 Markdown 和文本 PDF。", status_code=422)
