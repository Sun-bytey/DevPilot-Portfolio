"""Stateless deterministic providers for isolated process-failure tests."""

import hashlib
import json

from devpilot.llm.client import ChatClient
from devpilot.llm.embeddings import EmbeddingClient
from devpilot.llm.schemas import ChatResult, EmbeddingResult, ToolCall
from devpilot.llm.usage import Usage
from devpilot.retrieval.tokenization import tokenize


class FixtureAgent(ChatClient):
    def __init__(self, settings):
        self.settings, self.calls = settings, 0

    async def complete(self, messages, **kwargs):
        self.calls += 1
        schema = kwargs.get("response_model")
        calls, data = [], None
        if schema and schema.__name__ == "IntentPlan":
            data = {
                "task_type": "draft_issue",
                "normalized_question": "核对领取并拟定草稿",
                "product_version": "v2.1",
                "missing_required_fields": [],
                "plan": ["查询资料", "核对工单", "拟定草稿"],
            }
        elif schema is None:
            step = (
                max(
                    [
                        int(call.id.split("-")[-1])
                        for item in messages
                        for call in item.tool_calls
                        if call.id.startswith("fixture-")
                    ],
                    default=0,
                )
                + 1
            )
            results = [json.loads(item.content) for item in messages if item.role == "tool"]
            if step == 1:
                name, args = "search_knowledge", {"query": "领取", "top_k": 1}
            elif step == 2:
                name, args = "search_issues", {"query": "领取", "limit": 2}
            elif step == 3:
                name, args = "get_issue", {"issue_id": results[-1]["data"]["issues"][0]["issue_id"]}
            else:
                name, args = (
                    "propose_issue",
                    {
                        "title": "故障恢复验证：领取幂等修复",
                        "description": "确定性故障测试草稿，不是模型评价结果。",
                        "steps": ["同键重试"],
                        "criteria": ["仅创建一次并返回原回执"],
                        "priority": "high",
                        "evidence_ids": results[-1]["evidence_ids"],
                    },
                )
            calls = [ToolCall(id=f"fixture-{step}", name=name, arguments=args)]
        else:
            payload = json.loads(messages[-1].content)
            label = payload["sources"][0]["evidence_id"]
            candidate = payload.get("validated_candidate")
            labels = list(dict.fromkeys([label, *(candidate["evidence_ids"] if candidate else [])]))
            data = {
                "status": "answered",
                "summary": "确定性夹具依据来源核对幂等。",
                "observed_facts": [{"text": "领取使用幂等键。", "evidence_ids": [label]}],
                "citations": labels,
                "issue_draft": None,
                "issue_receipt": None,
            }
        return ChatResult(
            content=json.dumps(data, ensure_ascii=False) if data else "继续查询。",
            structured=data,
            tool_calls=calls,
            finish_reason="tool_calls" if calls else "stop",
            usage=Usage(input_tokens=600, output_tokens=100, total_tokens=700),
        )

    async def aclose(self):
        pass


class FixtureEmbedding(EmbeddingClient):
    def __init__(self, settings):
        self.settings = settings

    async def embed_texts(self, texts, *, purpose="document"):
        vectors = []
        for body in texts:
            vector = [0.0] * 512
            for word in tokenize(body):
                vector[int(hashlib.sha256(word.encode()).hexdigest()[:8], 16) % 512] += 1
            vector[511] += 0.001
            vectors.append(vector)
        return EmbeddingResult(
            vectors=vectors,
            model=self.settings.embedding_model,
            dimension=512,
            profile=self.settings.embedding_profile,
            duration_ms=1,
        )
