import secrets

import pytest
from backend.tests.integration.test_multi_agent import MultiFixture
from backend.tests.integration.test_single_agent import ScriptedAgent
from evals.environment import EvaluationEnvironment, checked
from evals.experiment import clear_retrieval, execute_case
from evals.protocol import load_samples, register
from sqlalchemy import text

from devpilot.config import PROJECT_ROOT, Settings, get_settings


@pytest.mark.integration
async def test_formal_v2_historical_business_versions_are_retrievable():
    expected_ids = {"K-V2-001", "K-V2-002", "K-V2-003"}
    samples = {
        sample.id: sample for sample in load_samples("heldout-v2") if sample.id in expected_ids
    }
    assert set(samples) == expected_ids
    environment = EvaluationEnvironment(get_settings(), secrets.token_urlsafe(32), 18268)
    try:
        await environment.prepare()
        _, settings = await environment.clone(1)
        async with environment.client(settings) as (app, client):
            await environment.login(client)
            for sample in samples.values():
                response = checked(
                    await client.post(
                        f"/spaces/{environment.space_id}/search",
                        json={
                            "query": sample.question,
                            "product_version": sample.product_version,
                            "config": {"mode": "hybrid", "top_k": 8, "context_tokens": 6000},
                        },
                    )
                )
                expected = sample.relevant_sources[0].filename
                matched = {
                    environment.sources.get(hit["version_id"], {}).get("filename")
                    for hit in response["hits"]
                }
                assert expected in matched, (sample.id, expected, matched)
    finally:
        await environment.close()


@pytest.mark.integration
async def test_evaluation_copy_cache_reset_sequence_and_cleanup():
    environment = EvaluationEnvironment(get_settings(), secrets.token_urlsafe(32), 18268)
    try:
        preparation = await environment.prepare()
        assert preparation["index_states"] == [["ready", 15]]
        schema, settings = await environment.clone(1)
        async with environment.client(settings) as (app, client):
            async with app.state.engine.connect() as connection:
                assert (
                    await environment.state_fingerprint(connection, schema)
                    == environment.fingerprint
                )
                original_sequence = await connection.scalar(
                    text("SELECT last_value FROM issue_number_seq")
                )
            await environment.login(client)
            search = {
                "query": "X-Request-Key 与什么绑定",
                "product_version": "v2.1",
                "config": {"mode": "vector"},
            }
            cold = checked(await client.post(f"/spaces/{environment.space_id}/search", json=search))
            warm = checked(await client.post(f"/spaces/{environment.space_id}/search", json=search))
            assert cold["hits"] and not cold["cache_hit"] and warm["cache_hit"]
            assert [hit["chunk_id"] for hit in cold["hits"]] == [
                hit["chunk_id"] for hit in warm["hits"]
            ]
            await clear_retrieval(app)
            reset = checked(
                await client.post(f"/spaces/{environment.space_id}/search", json=search)
            )
            assert not reset["cache_hit"]
            issue = checked(
                await client.post(
                    f"/spaces/{environment.space_id}/issues",
                    json={
                        "title": "S11C clone sequence check",
                        "description": "Private deterministic fixture only",
                        "reproduction_steps": ["Inspect cloned sequence"],
                        "acceptance_criteria": ["Original schema unchanged"],
                        "priority": "low",
                    },
                    headers={"Idempotency-Key": "s11c-clone-sequence"},
                )
            )
            assert int(issue["issue_no"].split("-")[-1]) == original_sequence + 1
        _, second_settings = await environment.clone(2)
        async with environment.client(second_settings) as (app, _):
            async with app.state.engine.connect() as connection:
                assert (
                    await environment.state_fingerprint(connection, environment.schema + "_2")
                    == environment.fingerprint
                )
                assert (
                    await connection.scalar(text("SELECT last_value FROM issue_number_seq"))
                    == original_sequence
                )
    finally:
        await environment.close()
    assert not environment.owned and not environment.uploads.exists()


@pytest.fixture
def evaluation_settings() -> Settings:
    return get_settings().model_copy(
        update={"llm_provider": "deepseek", "llm_model": "deepseek-flash"}
    )


@pytest.mark.integration
async def test_evaluation_operator_actions_use_real_approvals_and_mcp(
    evaluation_settings, monkeypatch, tmp_path
):
    class DeterministicAgent(ScriptedAgent):
        async def aclose(self):
            pass

    monkeypatch.setattr("devpilot.main.ChatClient", DeterministicAgent)
    environment = EvaluationEnvironment(evaluation_settings, secrets.token_urlsafe(32), 18268)
    environment.output = tmp_path
    plan = register(
        [PROJECT_ROOT / "evals/configs/single-agent.yaml"],
        "heldout",
        3,
        "formal",
        None,
        evaluation_settings,
    )
    expected = {"T-H-001", "T-H-002", "T-H-003", "T-H-004", "T-H-005", "T-H-006"}
    try:
        await environment.prepare()
        for index, slot in enumerate(
            (
                slot
                for slot in plan["slots"]
                if slot["repeat"] == 1 and slot["sample_id"] in expected
            ),
            1,
        ):
            row = await execute_case(environment, index, slot, plan)
            assert row["status"] == "recorded", row.get("error")
            assert row["contract"]["passed"], (slot, row["contract"], row["run"])
    finally:
        await environment.close()


@pytest.mark.integration
async def test_evaluation_budget_timeout_revocation_cancel_and_nested_fixtures(
    evaluation_settings, monkeypatch, tmp_path
):
    class DeterministicAgent(ScriptedAgent):
        async def aclose(self):
            pass

    monkeypatch.setattr("devpilot.main.ChatClient", DeterministicAgent)
    environment = EvaluationEnvironment(evaluation_settings, secrets.token_urlsafe(32), 18268)
    environment.output = tmp_path
    plan = register(
        [PROJECT_ROOT / "evals/configs/single-agent.yaml"],
        "development",
        1,
        "preflight",
        ["T-D-007", "T-D-008", "T-D-010", "T-D-011", "T-D-012"],
        evaluation_settings,
    )
    cancel_plan = register(
        [PROJECT_ROOT / "evals/configs/single-agent.yaml"],
        "heldout",
        3,
        "formal",
        None,
        evaluation_settings,
    )
    try:
        await environment.prepare()
        for index, slot in enumerate(plan["slots"], 1):
            row = await execute_case(environment, index, slot, plan)
            assert row["status"] == "recorded", row.get("error")
            assert row["contract"]["passed"], (slot, row["contract"], row["run"])
        cancel = next(slot for slot in cancel_plan["slots"] if slot["sample_id"] == "T-H-008")
        row = await execute_case(environment, 10, cancel, cancel_plan)
        assert row["status"] == "recorded", row.get("error")
        assert row["contract"]["passed"], (row.get("contract"), row["run"])

        class DeterministicMulti(MultiFixture):
            async def aclose(self):
                pass

        monkeypatch.setattr("devpilot.main.ChatClient", DeterministicMulti)
        multi = register(
            [PROJECT_ROOT / "evals/configs/multi-agent.yaml"],
            "heldout",
            3,
            "formal",
            None,
            evaluation_settings,
        )
        nested = next(slot for slot in multi["slots"] if slot["sample_id"] == "T-H-007")
        row = await execute_case(environment, 11, nested, multi)
        assert row["status"] == "recorded", row.get("error")
        assert row["contract"]["passed"], (row.get("contract"), row["run"])
    finally:
        await environment.close()
