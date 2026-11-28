import sys
import threading
from collections import OrderedDict
from dataclasses import dataclass

from rank_bm25 import BM25Okapi  # type: ignore[import-untyped]


@dataclass
class LexicalIndex:
    ids: list[str]
    tokens: list[list[str]]
    model: BM25Okapi
    size: int


class BM25Cache:
    def __init__(self) -> None:
        self.entries: OrderedDict[str, LexicalIndex] = OrderedDict()
        self.guard = threading.Lock()

    def rank(
        self,
        key: str,
        ids: list[str],
        corpus: list[list[str]],
        query: list[str],
        entries: int,
        byte_limit: int,
    ) -> list[str]:
        if not corpus or not query or not any(corpus):
            return []
        with self.guard:
            index = self.entries.pop(key, None)
            if index is None:
                model = BM25Okapi(corpus, k1=1.5, b=0.75)
                size = sum(
                    sys.getsizeof(item) + sum(sys.getsizeof(token) for token in item)
                    for item in corpus
                )
                size += sum(
                    sys.getsizeof(row)
                    + sum(sys.getsizeof(k) + sys.getsizeof(v) for k, v in row.items())
                    for row in model.doc_freqs
                )
                size += sys.getsizeof(model.idf) + sum(
                    sys.getsizeof(k) + sys.getsizeof(v) for k, v in model.idf.items()
                )
                size += sys.getsizeof(model.doc_len) + sum(sys.getsizeof(i) for i in ids)
                index = LexicalIndex(ids, corpus, model, size)
            if entries and index.size <= byte_limit:
                self.entries[key] = index
            while (
                len(self.entries) > entries
                or sum(i.size for i in self.entries.values()) > byte_limit
            ):
                self.entries.popitem(last=False)
            scores = index.model.get_scores(query)
            words = set(query)
            matches = [
                (index.ids[i], float(score))
                for i, score in enumerate(scores)
                if words.intersection(index.tokens[i])
            ]
        return [item[0] for item in sorted(matches, key=lambda item: (-item[1], item[0]))[:20]]


cache = BM25Cache()
