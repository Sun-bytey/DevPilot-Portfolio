import asyncio
import hashlib
import math
from collections.abc import Sequence
from time import perf_counter
from typing import Literal

from fastembed import TextEmbedding

from devpilot.config import PROJECT_ROOT, Settings
from devpilot.llm.client import ModelError
from devpilot.llm.schemas import EmbeddingResult


class EmbeddingClient:
    """Lazy, CPU-only local inference, serialized and moved off the API event loop."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._model: TextEmbedding | None = None
        self._lock = asyncio.Lock()

    def _embed(self, texts: list[str], purpose: Literal["document", "query"]) -> list[list[float]]:
        configuration = self.settings
        if (
            configuration.embedding_provider != "fastembed"
            or not configuration.embedding_model
            or configuration.embedding_profile in {"", "unconfigured"}
        ):
            raise ModelError("embedding_not_configured")
        if self._model is None:
            model_path = configuration.embedding_model_path
            if model_path is not None:
                if not model_path.is_absolute():
                    model_path = PROJECT_ROOT / model_path
                weight = model_path / "model_optimized.onnx"
                with weight.open("rb") as stream:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
                if digest != configuration.embedding_model_sha256:
                    raise ModelError("embedding_checksum_mismatch", schema=True)
            self._model = TextEmbedding(
                model_name=configuration.embedding_model,
                cache_dir=str(configuration.embedding_cache_dir),
                threads=2,
                providers=["CPUExecutionProvider"],
                specific_model_path=str(model_path) if model_path is not None else None,
            )
        inputs = texts
        if purpose == "query" and configuration.embedding_model == "BAAI/bge-small-zh-v1.5":
            inputs = ["为这个句子生成表示以用于检索相关文章：" + item for item in texts]
        return [vector.tolist() for vector in self._model.embed(inputs, batch_size=16)]

    async def embed_texts(
        self, texts: Sequence[str], *, purpose: Literal["document", "query"] = "document"
    ) -> EmbeddingResult:
        if not texts or len(texts) > 128 or any(not item.strip() for item in texts):
            raise ValueError("embedding requires 1-128 non-empty texts")
        if purpose not in {"document", "query"}:
            raise ValueError("invalid embedding purpose")
        started = perf_counter()
        async with self._lock:
            task = asyncio.create_task(asyncio.to_thread(self._embed, list(texts), purpose))
            try:
                vectors = await asyncio.shield(task)
            except asyncio.CancelledError:
                # The CPU thread cannot be cancelled; finish before releasing its instance lock.
                try:
                    await task
                except Exception:
                    pass
                raise
            except ModelError:
                raise
            except Exception:
                raise ModelError("local_embedding_failed") from None
        dimension = self.settings.embedding_dim
        if len(vectors) != len(texts) or any(
            len(vector) != dimension or not all(math.isfinite(value) for value in vector)
            for vector in vectors
        ):
            raise ModelError("embedding_shape_mismatch", schema=True)
        return EmbeddingResult(
            vectors=vectors,
            model=self.settings.embedding_model,
            dimension=dimension,
            profile=self.settings.embedding_profile,
            duration_ms=round((perf_counter() - started) * 1000, 2),
        )
