import bisect
import hashlib
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from uuid import UUID, uuid5

from tokenizers import Tokenizer

from devpilot.knowledge.schemas import ChunkDraft, Locator, ParsedBlock, ParsedDocument

TOKENIZER_SHA256 = "48cea5d44424912a6fd1ea647bf4fe50b55ab8b1e5879c3275f80e339e8fae26"
CHUNKER_VERSION = "structure-bge512-510-80-v1"


@lru_cache(maxsize=1)
def tokenizer() -> Tokenizer:
    path = Path(__file__).with_name("tokenizer") / "tokenizer.json"
    if hashlib.sha256(path.read_bytes()).hexdigest() != TOKENIZER_SHA256:
        raise RuntimeError("Pinned tokenizer checksum mismatch")
    result = Tokenizer.from_file(str(path))
    result.no_truncation()
    result.no_padding()
    return result


def token_count(text: str) -> int:
    return len(tokenizer().encode(text, add_special_tokens=False).ids)


@dataclass(frozen=True)
class ChunkConfig:
    target_tokens: int = 600
    overlap_tokens: int = 80
    max_tokens: int = 900

    def effective(self) -> tuple[int, int, int]:
        maximum = min(self.max_tokens, 510)
        target = min(self.target_tokens, maximum)
        if maximum < 4 or target < 4 or not 0 <= self.overlap_tokens < target:
            raise ValueError("Chunk limits require 4 <= target <= maximum and overlap < target")
        return target, self.overlap_tokens, maximum


def _span(block: ParsedBlock, start: int, end: int) -> Locator:
    result = block.locator.model_copy(
        update={
            "char_start": block.locator.char_start + start,
            "char_end": block.locator.char_start + end,
        }
    )
    if result.kind == "markdown":
        assert block.locator.line_start is not None
        result.line_start = block.locator.line_start + block.text[:start].count("\n")
        result.line_end = result.line_start + block.text[start:end].rstrip("\n").count("\n")
    return result


def chunk_document(
    parsed: ParsedDocument,
    document_id: UUID,
    version_id: UUID,
    applicable_versions: list[str],
    config: ChunkConfig | None = None,
) -> list[ChunkDraft]:
    selected = config or ChunkConfig()
    target, overlap, maximum = selected.effective()
    groups: list[list[ParsedBlock]] = []
    for block in parsed.blocks:
        if (
            not groups
            or block.kind == "code"
            or groups[-1][-1].kind == "code"
            or block.heading_path != groups[-1][-1].heading_path
            or block.locator.page_start != groups[-1][-1].locator.page_start
        ):
            groups.append([block])
        else:
            groups[-1].append(block)
    chunks: list[ChunkDraft] = []
    for group in groups:
        text = "\n".join(block.text for block in group)
        ranges = []
        position = 0
        for block in group:
            ranges.append((position, position + len(block.text), block))
            position += len(block.text) + 1
        encoding = tokenizer().encode(text, add_special_tokens=False)
        offsets = encoding.offsets
        if not offsets:
            continue
        starts = [start for start, _ in offsets]
        start_token = 0
        previous_ordinal = None
        while start_token < len(offsets):
            start = 0 if start_token == 0 else offsets[start_token][0]
            end_token = min(len(offsets), start_token + target)
            end = len(text) if end_token == len(offsets) else offsets[end_token - 1][1]
            if end_token < len(offsets):
                boundaries = [last for _, last, _ in ranges if start < last <= end]
                if boundaries and token_count(text[start : boundaries[-1]]) >= target // 2:
                    end = boundaries[-1]
                elif group[0].kind == "code":
                    newline = text.rfind("\n", start + 1, end)
                    if newline > start and token_count(text[start : newline + 1]) >= target // 2:
                        end = newline + 1
            while token_count(text[start:end]) > maximum:
                end_token -= 1
                if end_token <= start_token:
                    raise ValueError("Unable to split source within tokenizer limit")
                end = offsets[end_token - 1][1]
            body = text[start:end]
            spans = [
                _span(block, max(start, first) - first, min(end, last) - first)
                for first, last, block in ranges
                if max(start, first) < min(end, last)
            ]
            first_span, last_span = spans[0], spans[-1]
            locator = first_span.model_copy(
                update={
                    "line_end": last_span.line_end,
                    "page_end": last_span.page_end,
                    "paragraph_end": last_span.paragraph_end,
                    "char_end": last_span.char_end,
                }
            )
            ordinal = len(chunks)
            chunks.append(
                ChunkDraft(
                    id=uuid5(version_id, f"{CHUNKER_VERSION}:{ordinal}"),
                    document_id=document_id,
                    version_id=version_id,
                    ordinal=ordinal,
                    heading_path=group[0].heading_path,
                    applicable_versions=applicable_versions,
                    locator=locator,
                    source_spans=spans,
                    text=body,
                    sha256=hashlib.sha256(body.encode()).hexdigest(),
                    tokens=token_count(body),
                    parser_version=parsed.parser_version,
                    chunker_version=CHUNKER_VERSION,
                    language=group[0].language,
                    continued_from=previous_ordinal if group[0].kind == "code" else None,
                )
            )
            previous_ordinal = ordinal
            if end == len(text):
                break
            finished = bisect.bisect_left(starts, end)
            start_token = max(start_token + 1, finished - overlap)
    return chunks
