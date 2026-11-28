"""Parse and chunk a local source without indexing or model calls."""

import argparse
import json
from pathlib import Path
from uuid import UUID

from devpilot.knowledge.chunking import ChunkConfig, chunk_document
from devpilot.knowledge.parsing import parse_document


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--document-id", type=UUID, default=UUID(int=1))
    parser.add_argument("--version-id", type=UUID, default=UUID(int=2))
    parser.add_argument("--applicable-version", action="append", default=None)
    arguments = parser.parse_args()
    suffix = arguments.source.suffix.lower()
    if suffix not in {".md", ".markdown", ".pdf"}:
        parser.error("source must be Markdown or PDF")
    mime = "application/pdf" if suffix == ".pdf" else "text/markdown"
    parsed = parse_document(arguments.source, mime)
    chunks = chunk_document(
        parsed,
        arguments.document_id,
        arguments.version_id,
        arguments.applicable_version or ["*"],
    )
    output = {
        "source": arguments.source.name,
        "effective_chunk_limits": ChunkConfig().effective(),
        "parsed": parsed.model_dump(mode="json"),
        "chunks": [chunk.model_dump(mode="json") for chunk in chunks],
    }
    content = json.dumps(output, ensure_ascii=False, indent=2) + "\n"
    if arguments.output:
        arguments.output.parent.mkdir(parents=True, exist_ok=True)
        arguments.output.write_text(content, encoding="utf-8", newline="\n")
        print(
            json.dumps(
                {
                    "blocks": len(parsed.blocks),
                    "chunks": len(chunks),
                    "warnings": parsed.warnings,
                }
            )
        )
    else:
        print(content, end="")


if __name__ == "__main__":
    main()
