"""Explicit S10A real-model context and browser acceptance in a private schema."""

import argparse
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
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
from devpilot.runs.models import Run
from devpilot.runs.runner import execute_rag
from playwright.sync_api import expect, sync_playwright
from pydantic import SecretStr
from redis.asyncio import Redis
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from verify_s02_browser import available, no_overflow, run_async, stop_owned, wait_ready

BASE = "http://127.0.0.1:5105"


def acceptance(report_path: Path) -> None:
    for port in (5105, 8105, 18265):
        available(port)
    settings = get_settings()
    schema = "s10a_browser_" + uuid4().hex
    assert re.fullmatch(r"s10a_browser_[a-f0-9]{32}", schema)
    password, token = secrets.token_urlsafe(24), secrets.token_urlsafe(32)
    prefix = "devpilot:" + schema
    ledger = PROJECT_ROOT / "var/acceptance/S10A-budget.json"
    assets = PROJECT_ROOT / "docs/acceptance/S10A-assets"
    assets.mkdir(parents=True, exist_ok=True)
    parent = (PROJECT_ROOT / "var/uploads/.acceptance").resolve()
    assert parent.is_relative_to(PROJECT_ROOT.resolve())
    parent.mkdir(parents=True, exist_ok=True)
    uploads = tempfile.TemporaryDirectory(prefix="s10a-", dir=parent)
    assert Path(uploads.name).resolve().is_relative_to(parent)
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
        LLM_BASE_URL="http://127.0.0.1:18265",
        LLM_API_KEY=token,
        LLM_MAX_RETRIES="0",
        API_PROXY_TARGET="http://127.0.0.1:8105",
        DEVPILOT_BROWSER_PASSWORD=password,
        EXECUTION_LOCK_ROOT=str(PROJECT_ROOT / "var" / "acceptance" / schema),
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
        }
    )
    embedding = EmbeddingClient(isolated)
    processes, handles = [], []
    report = {
        "stage": "S10A",
        "passed": False,
        "started_at": datetime.now(UTC).isoformat(),
        "runtime": "isolated host API/Vite and direct production Runner; real PostgreSQL/Redis, CPU embedding and guarded official model; no Celery claim",
        "cases": [],
        "runs": [],
        "screenshots": [],
        "budget_limit_cny": 1,
    }

    async def schema_action(drop=False):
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

    def start(name, args, env):
        handle = (PROJECT_ROOT / "var/logs" / ("s10a-browser-" + name + ".log")).open(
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

    async def execute(rid):
        engine = create_engine(isolated)
        chat = ChatClient(isolated)
        try:
            async with create_session_factory(engine)() as session:
                jid = await session.scalar(
                    select(Job.id).where(
                        Job.resource_id == UUID(rid), Job.kind == "rag_run"
                    )
                )
            assert jid
            await execute_rag(jid, 1, isolated, embedding, chat)
            async with create_session_factory(engine)() as session:
                run = await session.get(Run, UUID(rid))
                calls = list(
                    await session.scalars(
                        select(ModelCall).where(ModelCall.run_id == run.id)
                    )
                )
                return {
                    "id": rid,
                    "status": run.status,
                    "error": run.error,
                    "result": run.result,
                    "context": run.context_snapshot,
                    "usage_totals": run.usage_totals,
                    "model_calls": [
                        {
                            "purpose": row.purpose,
                            "status": row.status,
                            "usage": row.usage,
                        }
                        for row in calls
                    ],
                }
        finally:
            await chat.aclose()
            await engine.dispose()

    async def clear_keys():
        redis = Redis.from_url(settings.redis_url.get_secret_value())
        try:
            keys = [key async for key in redis.scan_iter(match=prefix + ":*")]
            if keys:
                await redis.delete(*keys)
        finally:
            await redis.aclose()

    run_async(schema_action())
    try:
        config = Config(str(PROJECT_ROOT / "backend/alembic.ini"))
        config.attributes["database_url"] = url
        command.upgrade(config, "head")
        command.check(config)
        run_async(initialize_checkpoints(isolated))
        account = subprocess.run(
            [
                sys.executable,
                "-m",
                "devpilot.cli",
                "account",
                "create",
                "memory-owner",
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
                "S10A",
                "--budget-cny",
                "1",
                "--ledger",
                str(ledger),
                "--port",
                "18265",
            ],
            gateway_env,
        )
        wait_ready("http://127.0.0.1:18265/health", gateway)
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
                "8105",
            ],
            environment,
        )
        wait_ready("http://127.0.0.1:8105/api/v1/health/ready", api)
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
                "5105",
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
                "/auth/login", json={"username": "memory-owner", "password": password}
            )
            assert login.status_code == 200
            client.headers["X-CSRF-Token"] = login.json()["csrf_token"]
            created = client.post(
                "/spaces",
                json={"name": "S10A 会话与记忆验收（自编资料）"},
                headers={"Idempotency-Key": str(uuid4())},
            )
            assert created.status_code == 201
            sid = created.json()["id"]
            uploaded = client.post(
                f"/spaces/{sid}/documents",
                data={
                    "title": "DemoShop v2.1 幂等说明（自编）",
                    "applicable_versions": '["v2.1"]',
                },
                files={
                    "file": (
                        "memory-acceptance.md",
                        "# DemoShop v2.1\n\n领取接口 POST /api/claims 使用 Idempotency-Key。相同键与相同载荷返回原回执，键保存24小时。相同键不同载荷返回409。验收时确认重复请求只产生一条记录。\n".encode(),
                        "text/markdown",
                    )
                },
                headers={"Idempotency-Key": str(uuid4())},
            )
            assert uploaded.status_code == 202, uploaded.text
            run_async(
                execute_index(UUID(uploaded.json()["job_id"]), 1, isolated, embedding)
            )
            conversation = client.post(
                f"/spaces/{sid}/conversations",
                json={"title": "v2.1 的幂等验收条件"},
                headers={"Idempotency-Key": str(uuid4())},
            )
            assert conversation.status_code == 201
            cid = conversation.json()["id"]

            def task(question):
                response = client.post(
                    f"/conversations/{cid}/runs",
                    json={
                        "input": question,
                        "product_version": "v2.1",
                        "agent_mode": "rag",
                    },
                    headers={"Idempotency-Key": str(uuid4())},
                )
                assert response.status_code == 202, response.text
                with ThreadPoolExecutor(max_workers=1) as executor:
                    value = executor.submit(
                        run_async, execute(response.json()["id"])
                    ).result()
                report["runs"].append(value)
                assert value["status"] == "succeeded", (value["status"], value["error"])
                return value

            first = task(
                "请记住：以后回答请先列出验收步骤。DemoShop v2.1 的领取接口如何核对重复请求？"
            )
            candidates = client.get(f"/spaces/{sid}/memories").json()["items"]
            assert candidates and all(
                item["status"] == "candidate" for item in candidates
            )
            assert first["context"]["memories"] == []
            candidate = candidates[0]
            for index in range(7):
                last = task(
                    f"继续核对DemoShop v2.1 的领取接口，第{index + 1}轮：相同幂等键的保存时间、载荷变化和原回执有什么验收条件？"
                )
            assert (
                last["context"]["summary"]
                and len(last["context"]["recent_messages"]) == 6
            )
            detail = client.get(f"/conversations/{cid}").json()
            assert (
                detail["summary"]
                and detail["summary_source_manifest"]["through_message_id"]
            )
            report["cases"].extend(
                [
                    "real_cpu_index_and_rag_answers",
                    "explicit_preference_real_candidate_not_auto_confirmed",
                    "eight_real_rounds_summary_range_versions_sources_and_current_run_usage",
                ]
            )

            with sync_playwright() as playwright:
                browser = playwright.chromium.launch()
                page = browser.new_page(viewport={"width": 1440, "height": 1000})
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.goto(BASE + "/login")
                page.get_by_label("用户名", exact=True).fill("memory-owner")
                page.get_by_label("密码", exact=True).fill(password)
                page.get_by_role("button", name="登录", exact=True).click()
                expect(
                    page.get_by_role("heading", name="我的空间", exact=True)
                ).to_be_visible()
                page.goto(BASE + f"/s/{sid}/memory")
                expect(
                    page.get_by_role("button", name="确认这条记忆").first
                ).to_be_visible()
                page.get_by_label("具体内容", exact=True).fill("回答先给出简短结论。")
                page.get_by_role("button", name="保存并确认", exact=True).click()
                expect(page.get_by_role("status")).to_contain_text("记忆已确认")

                def capture(name):
                    for suffix, width, height in [
                        ("desktop", 1440, 1000),
                        ("mobile", 390, 844),
                    ]:
                        page.set_viewport_size({"width": width, "height": height})
                        no_overflow(page)
                        path = assets / (name + "-" + suffix + ".png")
                        page.screenshot(path=str(path), full_page=True)
                        report["screenshots"].append(
                            str(path.relative_to(PROJECT_ROOT))
                        )

                capture("memories")
                row = page.locator(".memory-row").filter(has_text=candidate["content"])
                row.get_by_role("button", name="确认这条记忆", exact=True).click()
                expect(
                    row.get_by_role("button", name="确认这条记忆", exact=True)
                ).to_have_count(0)
                manual = next(
                    item
                    for item in client.get(f"/spaces/{sid}/memories").json()["items"]
                    if item["source_run_id"] is None
                )
                manual_row = page.locator(".memory-row").filter(
                    has_text=manual["content"]
                )
                manual_row.get_by_role("button", name="修改", exact=True).click()
                manual_row.get_by_label("修改内容", exact=True).fill(
                    "保留当前编辑中的验收条件。"
                )
                changed = client.patch(
                    f"/spaces/{sid}/memories/{manual['id']}",
                    json={
                        "content": "回答先给出简短结论，并说明版本条件。",
                        "expected_revision": manual["revision"],
                    },
                )
                assert changed.status_code == 200
                manual_row.get_by_role("button", name="保存修改", exact=True).click()
                expect(
                    manual_row.get_by_role("button", name="保存修改", exact=True)
                ).to_be_disabled()
                expect(manual_row.get_by_label("修改内容", exact=True)).to_have_value(
                    "保留当前编辑中的验收条件。"
                )
                capture("revision-conflict")
                page.once("dialog", lambda dialog: dialog.accept())
                manual_row.get_by_role(
                    "button", name="放弃修改并加载最新记忆", exact=True
                ).click()
                expect(
                    page.get_by_text("回答先给出简短结论，并说明版本条件。", exact=True)
                ).to_be_visible()
                confirmed = task(
                    "本次请使用英文解释DemoShop v2.1的Idempotency-Key验收条件，并说明采用的语言条件。"
                )
                assert candidate["id"] in [
                    item["id"] for item in confirmed["context"]["memories"]
                ]
                report["cases"].extend(
                    [
                        "browser_manual_confirm_and_candidate_confirm",
                        "real_api_revision_conflict_preserves_input",
                        "new_run_uses_confirmed_memory_and_current_explicit_request",
                    ]
                )
                page.goto(BASE + f"/s/{sid}/workspace/{cid}?run={confirmed['id']}")
                page.get_by_text("会话上下文", exact=True).click()
                expect(
                    page.get_by_role("heading", name="历史摘要", exact=True)
                ).to_be_visible()
                capture("conversation-summary")
                page.goto(BASE + f"/s/{sid}/memory")
                delete_row = page.locator(".memory-row").filter(
                    has_text=candidate["content"]
                )
                page.once("dialog", lambda dialog: dialog.accept())
                delete_row.get_by_role("button", name="删除", exact=True).click()
                expect(delete_row).to_have_count(0)
                after_delete = task(
                    "请按DemoShop v2.1资料解释相同键与不同载荷的处理条件。"
                )
                assert candidate["id"] not in [
                    item["id"] for item in after_delete["context"]["memories"]
                ]
                assert candidate["content"] not in json.dumps(
                    after_delete["context"], ensure_ascii=False
                )
                page.goto(BASE + f"/s/{sid}/workspace/{cid}?run={after_delete['id']}")
                page.get_by_text("会话上下文", exact=True).click()
                page.get_by_role("button", name="清空会话上下文", exact=True).click()
                page.get_by_role("button", name="确认清空上下文", exact=True).click()
                expect(
                    page.get_by_text("已清空此前上下文。", exact=False)
                ).to_be_visible()
                cleared = task("DemoShop v2.1 的幂等键保存多久？")
                assert (
                    cleared["context"]["recent_messages"] == []
                    and cleared["context"]["summary"] is None
                )
                report["cases"].extend(
                    [
                        "browser_delete_future_context_no_deleted_memory",
                        "browser_clear_context_old_history_retained_and_next_context_empty",
                    ]
                )
                report["javascript_errors"] = errors
                assert not errors
                browser.close()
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
        "--report", type=Path, default=Path("docs/acceptance/S10A-browser.json")
    )
    args = parser.parse_args()
    if not args.allow_paid_calls:
        parser.error("Explicit S10A 1 CNY authorization is required")
    acceptance(args.report)
