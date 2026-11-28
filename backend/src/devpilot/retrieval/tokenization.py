import logging
import re

import jieba  # type: ignore[import-untyped]

TOKENIZER_VERSION = "jieba-0.42.1-identifiers-v1"
jieba.setLogLevel(logging.WARNING)
PATTERN = re.compile(r"/[a-zA-Z0-9_./:{}-]+|[a-zA-Z_][a-zA-Z0-9_]*|\d+(?:\.\d+)*|[\u4e00-\u9fff]+")


def tokenize(value: str) -> list[str]:
    tokens: list[str] = []
    for part in PATTERN.findall(value):
        if re.fullmatch(r"[\u4e00-\u9fff]+", part):
            tokens.extend(item for item in jieba.cut(part, HMM=False) if item.strip())
        else:
            tokens.append(part.casefold())
            words = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", part)
            tokens.extend(
                word.casefold()
                for word in re.split(r"[^a-zA-Z0-9]+", words)
                if word and word.casefold() != part.casefold()
            )
    return tokens
