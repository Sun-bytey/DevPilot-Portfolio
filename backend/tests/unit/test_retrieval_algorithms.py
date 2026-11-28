import pytest

from devpilot.agent.validators import validate_analysis
from devpilot.errors import AppError
from devpilot.retrieval.bm25 import BM25Cache
from devpilot.retrieval.fusion import reciprocal_rank_fusion
from devpilot.retrieval.tokenization import tokenize
from devpilot.runs.schemas import AnalysisResult


def test_identifier_tokens_preserve_path_error_and_camel_case():
    words = tokenize("领取 POST /api/claims ERR_DUPLICATE_ORDER getClaimId")
    assert {
        "领取",
        "post",
        "/api/claims",
        "api",
        "claims",
        "err_duplicate_order",
        "err",
        "duplicate",
        "order",
        "getclaimid",
        "get",
        "claim",
        "id",
    } <= set(words)


def test_rrf_ranks_start_at_one_and_ties_are_stable():
    assert reciprocal_rank_fusion([["b", "a"], ["a", "b"]]) == [
        ("a", 1 / 61 + 1 / 62),
        ("b", 1 / 61 + 1 / 62),
    ]
    assert reciprocal_rank_fusion([]) == []
    assert reciprocal_rank_fusion([["a", "b"], ["b", "c"]], 1)[0][0] == "b"


def test_bm25_cache_enforces_count_memory_and_empty_corpus():
    cache = BM25Cache()
    assert cache.rank("empty", [], [], ["a"], 8, 100000) == []
    for number in range(9):
        assert cache.rank(
            str(number), ["x", "y"], [["claim"], ["timeout"]], ["claim"], 8, 100000
        ) == ["x"]
    assert len(cache.entries) == 8 and "0" not in cache.entries
    cache.rank("too-large", ["x"], [["claim"]], ["claim"], 8, 1)
    assert not cache.entries


@pytest.mark.parametrize(
    "citations,facts", [(["E404"], ["E404"]), (["E1"], []), (["E1", "E1"], ["E1"])]
)
def test_unbound_or_unused_or_duplicate_citations_are_rejected(citations, facts):
    result = AnalysisResult(
        status="answered",
        summary="资料结论",
        citations=citations,
        observed_facts=[{"text": "事实", "evidence_ids": facts}] if facts else [],
    )
    with pytest.raises(AppError):
        validate_analysis(result, {"E1"})
