import asyncio
from uuid import uuid4


def test_worker_reuses_one_loop_and_clients_and_closes_http_client(monkeypatch):
    from devpilot.jobs import tasks

    observations = []

    class Client:
        def __init__(self, settings):
            self.closed = 0

        async def aclose(self):
            self.closed += 1

    async def execute(job_id, generation, *, embedding, chat):
        observations.append((asyncio.get_running_loop(), embedding, chat))

    monkeypatch.setattr(tasks, "_runner", None)
    monkeypatch.setattr(tasks, "_embedding", None)
    monkeypatch.setattr(tasks, "_chat", None)
    monkeypatch.setattr(tasks, "EmbeddingClient", Client)
    monkeypatch.setattr(tasks, "ChatClient", Client)
    monkeypatch.setattr(tasks, "execute_rag", execute)
    try:
        tasks.rag_run.run(str(uuid4()), 1)
        tasks.rag_run.run(str(uuid4()), 1)
        assert all(observations[0][i] is observations[1][i] for i in range(3))
    finally:
        tasks.close_runtime()
    assert observations[0][2].closed == 1
