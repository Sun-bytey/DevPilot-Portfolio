from fastapi import APIRouter, Request

from devpilot.auth.dependencies import ActorDep
from devpilot.retrieval.rerank import rerank
from devpilot.retrieval.schemas import SearchInput, SearchResult
from devpilot.retrieval.service import retrieve, revalidate, select_context

router = APIRouter(tags=["retrieval"])


@router.post("/spaces/{space_id}/search", response_model=SearchResult)
async def search(data: SearchInput, actor: ActorDep, request: Request) -> SearchResult:
    state = request.app.state
    result = await retrieve(
        state.session_factory, actor, data, state.settings, state.embedding_client, state.redis
    )
    if data.config.mode == "hybrid_rerank":
        result = await rerank(
            result, data.query, state.session_factory, state.settings, state.chat_client
        )
    result = await revalidate(state.session_factory, actor, result)
    return select_context(result, data)
