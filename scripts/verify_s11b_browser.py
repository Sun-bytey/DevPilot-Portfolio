"""Explicit S11B paid metering/browser acceptance in a private schema."""

import argparse
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import httpx
from alembic import command
from alembic.config import Config
from devpilot.agent.checkpoints import checkpoint_schema, initialize_checkpoints
from devpilot.config import PROJECT_ROOT, get_settings
from devpilot.db import create_engine, create_session_factory
from devpilot.jobs.models import Job
from devpilot.knowledge.indexing import execute_index
from devpilot.llm.client import ChatClient
from devpilot.llm.embeddings import EmbeddingClient
from devpilot.llm.models import ModelCall
from devpilot.runs.models import Message, Run
from devpilot.runs.runner import execute_rag
from playwright.sync_api import expect, sync_playwright
from pydantic import SecretStr
from redis.asyncio import Redis
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from verify_s02_browser import available, no_overflow, run_async, stop_owned, wait_ready

BASE = "http://127.0.0.1:5107"


def acceptance(report_path: Path) -> None:
    for port in (5107, 8107, 18267):
        available(port)
    settings = get_settings()
    schema = "s11b_browser_" + uuid4().hex
    password, token = secrets.token_urlsafe(24), secrets.token_urlsafe(32)
    prefix = "devpilot:" + schema
    ledger = PROJECT_ROOT / "var/acceptance/S11B-budget.json"
    assets = PROJECT_ROOT / "docs/acceptance/S11B-assets"
    assets.mkdir(parents=True, exist_ok=True)
    parent = (PROJECT_ROOT / "var/uploads/.acceptance").resolve()
    assert parent.is_relative_to(PROJECT_ROOT.resolve())
    parent.mkdir(parents=True, exist_ok=True)
    uploads = tempfile.TemporaryDirectory(prefix="s11b-", dir=parent)
    assert Path(uploads.name).resolve().is_relative_to(parent)
    price_path = Path(uploads.name) / "prices.json"
    prices = json.loads(
        (PROJECT_ROOT / "backend/src/devpilot/llm/prices.v1.json").read_text("utf-8")
    )
    prices["version"] = "S11B-explicit-local-proxy-" + prices["version"]
    prices["entries"][0]["base_url"] = "http://127.0.0.1:18267"
    price_path.write_text(json.dumps(prices), encoding="utf-8")
    previous_requests = (
        len(json.loads(ledger.read_text("utf-8"))["requests"]) if ledger.exists() else 0
    )
    url = (
        make_url(settings.database_url.get_secret_value())
        .update_query_dict({"options": f"-csearch_path={schema}"})
        .render_as_string(hide_password=False)
    )
    environment = os.environ.copy()
    environment.update(
        DATABASE_URL=url,
        UPLOAD_ROOT=uploads.name,
        ALLOWED_ORIGINS=BASE,
        COOKIE_SECURE="false",
        AUTH_RATE_PREFIX=prefix + ":auth",
        RETRIEVAL_CACHE_PREFIX=prefix + ":retrieval",
        JOB_QUEUE_PREFIX=prefix + ":queue:",
        LLM_BASE_URL="http://127.0.0.1:18267",
        LLM_API_KEY=token,
        LLM_MAX_RETRIES="0",
        API_PROXY_TARGET="http://127.0.0.1:8107",
        DEVPILOT_BROWSER_PASSWORD=password,
        EXECUTION_LOCK_ROOT=str(PROJECT_ROOT / "var/acceptance" / schema),
        PRICE_TABLE_PATH=str(price_path),
    )
    isolated = settings.model_copy(
        update={
            "database_url": SecretStr(url),
            "upload_root": Path(uploads.name),
            "allowed_origins": BASE,
            "auth_rate_prefix": prefix + ":auth",
            "retrieval_cache_prefix": prefix + ":retrieval",
            "job_queue_prefix": prefix + ":queue:",
            "llm_base_url": environment["LLM_BASE_URL"],
            "llm_api_key": SecretStr(token),
            "llm_max_retries": 0,
            "execution_lock_root": Path(environment["EXECUTION_LOCK_ROOT"]),
            "price_table_path": price_path,
        }
    )
    embedding = EmbeddingClient(isolated)
    processes, handles = [], []
    report = {
        "stage": "S11B",
        "passed": False,
        "started_at": datetime.now(UTC).isoformat(),
        "runtime": "Private host API/Vite, direct production Runner and real stdio MCP; real CPU/PG/Redis/model; no Celery end-to-end claim",
        "budget_limit_cny": 1,
        "runs": [],
        "screenshots": [],
        "cases": [],
        "history_fixture": "Seven explicitly seeded user requests exercise summary accounting; these are not seven real model runs.",
        "price_policy": "Explicit private loopback proxy mapped to the verified official peak upper-bound price; no holiday or invoice assertion.",
    }

    async def schema_action(drop=False):
        assert schema.startswith("s11b_browser_") and len(schema) == 45
        engine = create_engine(settings)
        try:
            async with engine.begin() as connection:
                if drop:
                    await connection.execute(
                        text(
                            f'DROP SCHEMA IF EXISTS "{checkpoint_schema(schema)}" CASCADE'
                        )
                    )
                await connection.execute(
                    text(
                        f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'
                        if drop
                        else f'CREATE SCHEMA "{schema}"'
                    )
                )
        finally:
            await engine.dispose()

    async def clear_keys():
        redis = Redis.from_url(settings.redis_url.get_secret_value())
        try:
            keys = [key async for key in redis.scan_iter(match=prefix + "*")]
            if keys:
                await redis.delete(*keys)
        finally:
            await redis.aclose()

    def start(name, args, env):
        handle = (PROJECT_ROOT / "var/logs" / ("s11b-browser-" + name + ".log")).open(
            "wb"
        )
        handles.append(handle)
        process = subprocess.Popen(
            args,
            env=env,
            cwd=PROJECT_ROOT / "frontend" if name == "web" else PROJECT_ROOT,
            stdout=handle,
            stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
        processes.append(process)
        return process

    async def execute(rid, generation=1):
        engine = create_engine(isolated)
        chat = ChatClient(isolated)
        try:
            factory = create_session_factory(engine)
            async with factory() as session:
                jid = await session.scalar(
                    select(Job.id).where(
                        Job.resource_id == UUID(rid), Job.kind == "rag_run"
                    )
                )
            assert jid
            await execute_rag(jid, generation, isolated, embedding, chat)
            async with factory() as session:
                calls = list(
                    await session.scalars(
                        select(ModelCall).where(ModelCall.run_id == UUID(rid))
                    )
                )
                return [
                    {
                        "purpose": call.purpose,
                        "status": call.status,
                        "usage": call.usage,
                        "attempts": call.attempts,
                        "metering": call.metering,
                    }
                    for call in calls
                ]
        finally:
            await chat.aclose()
            await engine.dispose()

    async def seed_history(rid):
        engine = create_engine(isolated)
        try:
            factory = create_session_factory(engine)
            async with factory() as session, session.begin():
                current = await session.get(Run, UUID(rid))
                assert current
                messages = []
                for index in range(7):
                    hid = uuid4()
                    body = f"自编历史夹具第{index + 1}条：准备核对DemoShop v2.1的领取幂等与Webhook验签，尚未实测。"
                    created = datetime.now(UTC) - timedelta(minutes=8 - index)
                    session.add(
                        Run(
                            id=hid,
                            graph_thread_id=hid,
                            space_id=current.space_id,
                            owner_id=current.owner_id,
                            conversation_id=current.conversation_id,
                            status="succeeded",
                            input=body,
                            input_hash=hashlib.sha256(body.encode()).hexdigest(),
                            config_snapshot=current.config_snapshot,
                            corpus_manifest=current.corpus_manifest,
                            created_at=created,
                            finished_at=created,
                        )
                    )
                    messages.append(
                        Message(
                            run_id=hid,
                            conversation_id=current.conversation_id,
                            role="user",
                            content=body,
                            created_at=created,
                        )
                    )
                await session.flush()
                session.add_all(messages)
        finally:
            await engine.dispose()

    run_async(schema_action())
    try:
        config = Config(str(PROJECT_ROOT / "backend/alembic.ini"))
        config.attributes["database_url"] = url
        command.upgrade(config, "head")
        run_async(initialize_checkpoints(isolated))
        account = subprocess.run(
            [
                sys.executable,
                "-m",
                "devpilot.cli",
                "account",
                "create",
                "meter-owner",
                "--password-env",
                "DEVPILOT_BROWSER_PASSWORD",
            ],
            cwd=PROJECT_ROOT,
            env=environment,
            capture_output=True,
            check=False,
            timeout=30,
        )
        assert account.returncode == 0, "Private account setup failed"
        gateway_env = os.environ.copy()
        gateway_env.update(
            DEVPILOT_EVAL_GATEWAY_TOKEN=token, LLM_BASE_URL="https://api.deepseek.com"
        )
        gateway = start(
            "gateway",
            [
                sys.executable,
                "evals/gateway.py",
                "--allow-paid-calls",
                "--stage",
                "S11B",
                "--budget-cny",
                "1",
                "--ledger",
                str(ledger),
                "--port",
                "18267",
            ],
            gateway_env,
        )
        wait_ready("http://127.0.0.1:18267/health", gateway)
        api = start(
            "api",
            [
                sys.executable,
                "-m",
                "uvicorn",
                "devpilot.main:app",
                "--loop",
                "asyncio:SelectorEventLoop",
                "--host",
                "127.0.0.1",
                "--port",
                "8107",
            ],
            environment,
        )
        wait_ready("http://127.0.0.1:8107/api/v1/health/ready", api)
        node = shutil.which("node")
        assert node
        web = start(
            "web",
            [
                node,
                str(PROJECT_ROOT / "frontend/node_modules/vite/bin/vite.js"),
                "--host",
                "127.0.0.1",
                "--port",
                "5107",
                "--strictPort",
            ],
            environment,
        )
        wait_ready(BASE, web)
        with httpx.Client(
            base_url=BASE + "/api/v1",
            headers={"Origin": BASE},
            timeout=30,
            trust_env=False,
        ) as client:
            login = client.post(
                "/auth/login", json={"username": "meter-owner", "password": password}
            )
            assert login.status_code == 200
            client.headers["X-CSRF-Token"] = login.json()["csrf_token"]
            space = client.post(
                "/spaces",
                json={"name": "S11B 调用与费用验收（自编资料）"},
                headers={"Idempotency-Key": str(uuid4())},
            )
            assert space.status_code == 201
            sid = space.json()["id"]
            for filename in ("claims-v2.1.md", "webhook-policy-v2.1.md"):
                uploaded = client.post(
                    f"/spaces/{sid}/documents",
                    data={"title": filename, "applicable_versions": '["v2.1"]'},
                    files={
                        "file": (
                            filename,
                            (
                                PROJECT_ROOT / "samples/documents" / filename
                            ).read_bytes(),
                            "text/markdown",
                        )
                    },
                    headers={"Idempotency-Key": str(uuid4())},
                )
                assert uploaded.status_code == 202
                run_async(
                    execute_index(
                        UUID(uploaded.json()["job_id"]), 1, isolated, embedding
                    )
                )
            seeded = client.post(
                f"/spaces/{sid}/issues",
                json={
                    "title": "领取响应丢失后换键重试的核验",
                    "description": "自编模拟场景，重复写入风险尚待核验。",
                    "reproduction_steps": [
                        "原键提交领取后模拟响应丢失",
                        "使用新键重试",
                    ],
                    "acceptance_criteria": ["按规范保留原键", "同键同载荷返回原回执"],
                },
                headers={"Idempotency-Key": str(uuid4())},
            )
            assert seeded.status_code == 201

            def task(question, mode="multi", retrieval="hybrid"):
                conversation = client.post(
                    f"/spaces/{sid}/conversations",
                    json={"title": question[:60]},
                    headers={"Idempotency-Key": str(uuid4())},
                )
                assert conversation.status_code == 201
                cid = conversation.json()["id"]
                response = client.post(
                    f"/conversations/{cid}/runs",
                    json={
                        "input": question,
                        "product_version": "v2.1",
                        "agent_mode": mode,
                        "config": {"mode": retrieval},
                    },
                    headers={"Idempotency-Key": str(uuid4())},
                )
                assert response.status_code == 202
                rid = response.json()["id"]
                if mode == "rag":
                    run_async(seed_history(rid))
                with ThreadPoolExecutor(max_workers=1) as executor:
                    calls = executor.submit(run_async, execute(rid)).result()
                value = client.get(f"/runs/{rid}").json()
                report["runs"].append(
                    {
                        "id": rid,
                        "conversation_id": cid,
                        "status": value["status"],
                        "error": value["error"],
                        "result": value["result"],
                        "events": value["events"],
                        "usage_totals": value["usage_totals"],
                        "model_calls": calls,
                        "telemetry": client.get(f"/runs/{rid}/telemetry").json(),
                    }
                )
                assert value["status"] in {"succeeded", "waiting_approval"}, (
                    value["status"],
                    value["error"],
                )
                assert mode != "multi" or (
                    len(
                        [
                            event
                            for event in value["events"]
                            if event["type"] == "specialist.completed"
                        ]
                    )
                    == 2
                )
                return cid, value

            _, parallel = task(
                "DemoShop v2.1：请并行安排两个独立子任务，Research只核对领取接口的幂等键、载荷冲突和保留期；Analysis独立核对支付Webhook验签和event_id去重。分别查询各自资料，最后给出带引用的事实与尚未核验项，不拟工单。以后回答请使用简体中文，分别说明事实与待核验项。"
            )
            starts = [
                event["seq"]
                for event in parallel["events"]
                if event["type"] == "specialist.started"
            ]
            ends = [
                event["seq"]
                for event in parallel["events"]
                if event["type"] == "specialist.completed"
            ]
            assert parallel["status"] == "succeeded" and max(starts) < min(ends)
            draft_cid, pending = task(
                "DemoShop v2.1 的 POST /v2.1/claims 使用 X-Request-Key。"
                "自编案例工单关键词为‘领取响应丢失后换键重试’：同一逻辑领取已提交但响应丢失，"
                "客户端错误地生成新X-Request-Key重试；目标是按原键重试并返回原回执。"
                "先让Research查规范及该工单，再由Analysis依赖研究证据核对重复写入风险。"
                "拟定标题为‘领取响应丢失后的原键重试核验’的工单草稿：步骤为原键提交、模拟响应丢失、按原键重试；"
                "验收为同键同载荷只产生一条记录并返回原回执，同键异载荷报告IDEMPOTENCY_CONFLICT。仅核验本地自编场景。"
            )
            assert pending["status"] == "waiting_approval"
            research_done = next(
                event
                for event in pending["events"]
                if event["type"] == "specialist.completed"
                and event["payload"]["specialist"] == "research"
            )
            analysis_start = next(
                event
                for event in pending["events"]
                if event["type"] == "specialist.started"
                and event["payload"]["specialist"] == "analysis"
            )
            assert research_done["seq"] < analysis_start["seq"]
            _, rag = task(
                "DemoShop v2.1领取接口使用什么幂等键，同键同载荷与同键异载荷分别如何处理？",
                mode="rag",
                retrieval="hybrid_rerank",
            )
            assert rag["status"] == "succeeded"
            all_calls = [
                call
                for run in report["runs"]
                for call in run["telemetry"]["model_calls"]
            ]
            required = {
                "conversation_summary",
                "memory_proposal",
                "rerank",
                "rag_answer",
                "research_decide",
                "analysis_decide",
            }
            assert required <= {call["purpose"] for call in all_calls}
            assert {"research", "analysis"} <= {
                call["specialist"] for call in all_calls
            }
            assert all(
                run["telemetry"]["indexing"]["cost_estimate"] == "0.000000000000"
                for run in report["runs"]
            )
            paid_attempts = [
                attempt
                for call in all_calls
                if call["provider"] == "deepseek"
                for attempt in call["attempts"]
            ]
            records = json.loads(ledger.read_text("utf-8"))["requests"][
                previous_requests:
            ]
            assert all(row["status"] == "usage_recorded" for row in records)
            provider_usage = Counter(
                (
                    row["usage"]["prompt_tokens"],
                    row["usage"]["completion_tokens"],
                    row["usage"]["prompt_cache_hit_tokens"],
                )
                for row in records
            )
            api_usage = Counter(
                (
                    attempt["usage"]["input_tokens"],
                    attempt["usage"]["output_tokens"],
                    attempt["usage"]["cached_input_tokens"],
                )
                for attempt in paid_attempts
            )
            assert api_usage == provider_usage
            for attempt in paid_attempts:
                usage = attempt["usage"]
                expected = (
                    Decimal(usage["input_tokens"] - usage["cached_input_tokens"]) * 2
                    + Decimal(usage["cached_input_tokens"]) * Decimal("0.04")
                    + Decimal(usage["output_tokens"]) * 8
                ) / 1000000
                assert Decimal(attempt["cost_estimate"]) == expected
            report["metering_reconciliation"] = {
                "new_gateway_requests": len(records),
                "api_paid_attempts": len(paid_attempts),
                "usage_multisets_match": True,
                "decimal_cost_matches_provider_usage": True,
                "required_purposes": sorted(required),
            }
            report["cases"].extend(
                [
                    "real_model_independent_specialists_overlap",
                    "real_model_dependent_draft_waits_for_approval",
                    "real_cpu_and_stdio_source_queries",
                ]
            )
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                page = browser.new_page(viewport={"width": 1440, "height": 1000})
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.goto(BASE + "/login")
                page.get_by_label("用户名", exact=True).fill("meter-owner")
                page.get_by_label("密码", exact=True).fill(password)
                page.get_by_role("button", name="登录", exact=True).click()
                expect(
                    page.get_by_role("heading", name="我的空间", exact=True)
                ).to_be_visible()

                def capture(name):
                    for suffix, width, height in [
                        ("desktop", 1440, 1000),
                        ("mobile", 390, 844),
                    ]:
                        page.set_viewport_size({"width": width, "height": height})
                        no_overflow(page)
                        path = assets / (name + "-" + suffix + ".png")
                        page.locator("#run-metrics").evaluate(
                            "element => element.scrollIntoView({block: 'start'})"
                        )
                        page.screenshot(path=str(path), full_page=False)
                        report["screenshots"].append(
                            str(path.relative_to(PROJECT_ROOT))
                        )

                page.goto(BASE + f"/s/{sid}/runs/{rag['id']}")
                expect(
                    page.get_by_role("heading", name="调用与费用", exact=True)
                ).to_be_visible()
                expect(
                    page.get_by_role("heading", name="会话摘要", exact=True)
                ).to_be_visible()
                page.locator(".call-list > li details").first.click()
                capture("summary-rerank-metering")
                page.goto(BASE + f"/s/{sid}/runs/{parallel['id']}")
                expect(
                    page.get_by_role("heading", name="资料研究 · 结果整理", exact=True)
                ).to_be_visible()
                capture("multi-metering")
                page.goto(BASE + f"/s/{sid}/workspace/{draft_cid}?run={pending['id']}")
                button = page.get_by_role("button", name="批准并创建工单", exact=True)
                expect(button).to_be_enabled()
                with page.expect_response(
                    lambda response: (
                        "/decision" in response.url
                        and response.request.method == "POST"
                    )
                ) as deciding:
                    button.click()
                assert deciding.value.status == 200
                with ThreadPoolExecutor(max_workers=1) as executor:
                    calls = executor.submit(
                        run_async, execute(pending["id"], 2)
                    ).result()
                final = client.get(f"/runs/{pending['id']}").json()
                assert (
                    final["status"] == "succeeded" and final["result"]["issue_receipt"]
                )
                before = len(report["runs"][1]["model_calls"])
                assert len(calls) == before
                with ThreadPoolExecutor(max_workers=1) as executor:
                    executor.submit(run_async, execute(pending["id"], 2)).result()
                issues = client.get(f"/spaces/{sid}/issues").json()["items"]
                assert len(issues) == 2
                report["approval"] = {
                    "run_id": pending["id"],
                    "issue_receipt": final["result"]["issue_receipt"],
                    "new_model_calls": 0,
                    "issue_count_including_seed": len(issues),
                }
                approved_metrics = client.get(f"/runs/{pending['id']}/telemetry").json()
                assert (
                    approved_metrics["summary"]
                    == report["runs"][1]["telemetry"]["summary"]
                )
                assert any(
                    tool["name"] == "create_approved_issue"
                    and tool["status"] == "succeeded"
                    for tool in approved_metrics["tools"]
                )
                report["approved_telemetry"] = approved_metrics
                report["javascript_errors"] = errors
                assert not errors
                browser.close()
            report["cases"].extend(
                [
                    "browser_run_detail_real_metering",
                    "desktop_mobile_real_metering_and_browser_approval",
                    "browser_approve_same_run_unique_issue_and_no_new_models",
                ]
            )
        report["passed"] = True
    finally:
        for process in reversed(processes):
            stop_owned(process)
        for handle in handles:
            handle.close()
        run_async(clear_keys())
        run_async(schema_action(drop=True))
        uploads.cleanup()
        report.update(
            isolated_schema_removed=True,
            owned_processes_stopped=True,
            finished_at=datetime.now(UTC).isoformat(),
        )
        if ledger.exists():
            report["budget"] = json.loads(ledger.read_text("utf-8"))
        report_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-paid-calls", action="store_true")
    parser.add_argument(
        "--report", type=Path, default=Path("docs/acceptance/S11B-browser.json")
    )
    args = parser.parse_args()
    if not args.allow_paid_calls:
        parser.error("Explicit independent S11B 1 CNY authorization is required")
    acceptance(args.report)
