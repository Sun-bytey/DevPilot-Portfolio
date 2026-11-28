"""Explicit S09 isolated Linux faults, guarded real drafts, and browser recovery."""

import argparse
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import httpx
from alembic import command
from alembic.config import Config
from devpilot.agent.checkpoints import checkpoint_schema, initialize_checkpoints
from devpilot.config import PROJECT_ROOT, get_settings
from devpilot.db import create_engine
from playwright.sync_api import expect, sync_playwright
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.engine import make_url
from verify_s02_browser import (
    available,
    no_overflow,
    run_async,
    schema_action,
    stop_owned,
    wait_ready,
)

BASE = "http://127.0.0.1:5104"
PYTHON = "/app/backend/.venv/bin/python"


def acceptance(docker_exe: str, report_path: Path, *, capture: bool = True) -> None:
    for port in (5104, 8104, 18264):
        available(port)
    settings = get_settings()
    schema = "s09_browser_" + uuid4().hex
    password, token = secrets.token_urlsafe(24), secrets.token_urlsafe(32)
    names = {
        kind: "s09-" + kind + "-" + schema[-12:]
        for kind in ["redis", "agent", "index", "dispatcher", "tools"]
    }
    parent = (PROJECT_ROOT / "var/uploads/.acceptance").resolve()
    assert parent.is_relative_to(PROJECT_ROOT.resolve())
    parent.mkdir(parents=True, exist_ok=True)
    uploads = tempfile.TemporaryDirectory(prefix="s09-browser-", dir=parent)
    environment = os.environ.copy()
    environment.update(
        DATABASE_URL=make_url(settings.database_url.get_secret_value())
        .update_query_dict({"options": f"-csearch_path={schema}"})
        .render_as_string(hide_password=False),
        UPLOAD_ROOT=uploads.name,
        ALLOWED_ORIGINS=BASE,
        COOKIE_SECURE="false",
        APP_ENV="test",
        AUTH_RATE_PREFIX=schema + ":auth",
        RETRIEVAL_CACHE_PREFIX=schema + ":retrieval:",
        JOB_QUEUE_PREFIX=schema + ":queue:",
        LLM_BASE_URL="http://127.0.0.1:18264",
        LLM_API_KEY=token,
        LLM_MAX_RETRIES="0",
        AGENT_MAX_OUTPUT_TOKENS="1200",
        DEVPILOT_BROWSER_PASSWORD=password,
        DEVPILOT_EVAL_GATEWAY_TOKEN=token,
        API_PROXY_TARGET="http://127.0.0.1:8104",
    )
    linux = environment.copy()
    linux.update(
        DATABASE_URL=make_url(environment["DATABASE_URL"])
        .set(host="postgres", port=5432)
        .render_as_string(hide_password=False),
        REDIS_URL="redis://" + names["redis"] + ":6379/0",
        UPLOAD_ROOT="/app/var/uploads/.acceptance/" + Path(uploads.name).name,
    )
    isolated = settings.model_copy(
        update={"database_url": SecretStr(environment["DATABASE_URL"])}
    )
    owned, processes, handles = [], [], []
    ledger = PROJECT_ROOT / "var/acceptance/S09-budget.json"
    assets = PROJECT_ROOT / "docs/acceptance/S09-assets"
    assets.mkdir(parents=True, exist_ok=True)
    report = {
        "stage": "S09",
        "started_at": datetime.now(UTC).isoformat(),
        "passed": False,
        "runtime": "isolated Linux Celery/Dispatcher/Redis; real CPU embedding; host API/Vite",
        "sample": "self-authored corpus; no heldout calls",
        "cases": [],
        "faults": [],
        "screenshots_captured": capture,
    }

    def docker(*args, env=None, check=True):
        value = subprocess.run(
            [docker_exe, "--context", "desktop-linux", *args],
            cwd=PROJECT_ROOT,
            env=env,
            capture_output=True,
            check=False,
            text=True,
            timeout=180,
        )
        if check and value.returncode:
            raise RuntimeError("S09 Docker command failed: " + str(args[:2]))
        return value

    def start_container(kind, service, command_args=()):
        keys = [
            key
            for key in linux
            if key
            in {
                "DATABASE_URL",
                "REDIS_URL",
                "UPLOAD_ROOT",
                "APP_ENV",
                "LLM_BASE_URL",
                "LLM_API_KEY",
                "LLM_MAX_RETRIES",
                "AGENT_MAX_OUTPUT_TOKENS",
                "AUTH_RATE_PREFIX",
                "RETRIEVAL_CACHE_PREFIX",
                "JOB_QUEUE_PREFIX",
                "DEVPILOT_EVAL_GATEWAY_TOKEN",
            }
        ]
        docker(
            "compose",
            "run",
            "-d",
            "--no-deps",
            "--name",
            names[kind],
            "--label",
            "devpilot.acceptance=" + schema,
            "--volume",
            str(PROJECT_ROOT / "var/acceptance") + ":/app/var/acceptance",
            *[part for key in keys for part in ("--env", key)],
            service,
            *command_args,
            env=linux,
        )
        owned.append(names[kind])

    def helper(code):
        result = docker("exec", names["tools"], PYTHON, "-c", code)
        return result.stdout.strip()

    def start_api():
        handle = (PROJECT_ROOT / "var/logs/s09-browser-api.log").open("ab")
        handles.append(handle)
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "devpilot.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                "8104",
                "--loop",
                "asyncio:SelectorEventLoop",
            ],
            cwd=PROJECT_ROOT,
            env=environment,
            stdout=handle,
            stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        processes.append(process)
        wait_ready("http://127.0.0.1:8104/api/v1/health/ready", process)
        return process

    def wait_run(client, rid):
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            value = client.get("/runs/" + rid).json()
            if value["status"] not in {"queued", "running", "cancelling"}:
                return value
            time.sleep(0.3)
        raise TimeoutError("S09 worker did not finish")

    def crash(rid, generation, fault):
        code = f'''
import asyncio
from sqlalchemy import select
from uuid import UUID
from devpilot.db import create_engine, create_session_factory, load_models
from devpilot.jobs.models import Job
from devpilot.config import get_settings
async def main():
    load_models()
    engine = create_engine(get_settings())
    async with create_session_factory(engine)() as session:
        print(await session.scalar(select(Job.id).where(Job.resource_id == UUID("{rid}"))))
    await engine.dispose()
asyncio.run(main())
'''
        jid = helper(code)
        value = docker(
            "exec",
            "--env",
            "S09_FAULT=" + fault,
            names["tools"],
            PYTHON,
            "/app/backend/tests/resilience/worker_process.py",
            jid,
            str(generation),
            check=False,
        )
        assert value.returncode == 86, (fault, value.returncode, value.stderr[-1200:])
        return jid

    def scan():
        return int(
            helper(
                "import asyncio; from datetime import UTC,datetime,timedelta; "
                "from devpilot.config import get_settings; from devpilot.runs.recovery import recover_runs; "
                "from devpilot.db import load_models; load_models(); "
                "print(asyncio.run(recover_runs(get_settings(),now=datetime.now(UTC)+timedelta(seconds=90))))"
            )
        )

    def describe(rid):
        code = f'''
import asyncio, json
from uuid import UUID
from sqlalchemy import text
from devpilot.config import get_settings
from devpilot.db import create_engine
from devpilot.agent.graph import graph_snapshot
async def main():
    settings = get_settings()
    engine = create_engine(settings)
    async with engine.connect() as connection:
        params = {{"rid": UUID("{rid}")}}
        job = (await connection.execute(text("SELECT id,status,dispatch_generation,execution_generation,attempts,recoveries,last_error FROM jobs WHERE resource_id=:rid"), params)).mappings().one()
        outboxes = (await connection.execute(text("SELECT generation,attempts,published_at FROM job_outbox WHERE job_id=:jid ORDER BY generation"), {{"jid": job["id"]}})).mappings().all()
        calls = (await connection.execute(text("SELECT status,purpose,usage FROM model_calls WHERE run_id=:rid ORDER BY created_at"), params)).mappings().all()
        messages = await connection.scalar(text("SELECT count(*) FROM messages WHERE run_id=:rid AND role='assistant'"), params)
    snapshot = await graph_snapshot(settings, UUID("{rid}"))
    checkpoint = {{"next": snapshot.next, "checkpoint_id": snapshot.config["configurable"].get("checkpoint_id"), "interrupt_count": sum(len(task.interrupts) for task in snapshot.tasks)}} if snapshot else None
    print(json.dumps({{"job": dict(job), "outboxes": [dict(item) for item in outboxes], "checkpoint": checkpoint, "model_calls": [dict(item) for item in calls], "assistant_messages": messages}}, default=str))
    await engine.dispose()
asyncio.run(main())
'''
        return json.loads(helper(code))

    async def cleanup_schema():
        engine = create_engine(settings)
        try:
            async with engine.begin() as connection:
                assert schema.startswith("s09_browser_") and len(schema) == 44
                await connection.execute(
                    text(f'DROP SCHEMA IF EXISTS "{checkpoint_schema(schema)}" CASCADE')
                )
        finally:
            await engine.dispose()

    run_async(schema_action(settings, schema))
    try:
        config = Config(str(PROJECT_ROOT / "backend/alembic.ini"))
        config.attributes["database_url"] = environment["DATABASE_URL"]
        command.upgrade(config, "head")
        command.check(config)
        run_async(initialize_checkpoints(isolated))
        created = subprocess.run(
            [
                sys.executable,
                "-m",
                "devpilot.cli",
                "account",
                "create",
                "browser-owner",
                "--password-env",
                "DEVPILOT_BROWSER_PASSWORD",
            ],
            env=environment,
            cwd=PROJECT_ROOT,
            capture_output=True,
            check=False,
            timeout=30,
        )
        assert created.returncode == 0
        docker(
            "run",
            "-d",
            "--name",
            names["redis"],
            "--network",
            "devpilot_default",
            "--label",
            "devpilot.acceptance=" + schema,
            "redis:7.4-alpine",
        )
        owned.append(names["redis"])
        start_container("tools", "worker-agent", ("sleep", "infinity"))
        for kind in ("index", "agent", "dispatcher"):
            start_container(kind, "worker-" + kind if kind != "dispatcher" else kind)
        gateway = linux.copy()
        gateway.update(
            LLM_BASE_URL="https://api.deepseek.com",
            LLM_API_KEY=settings.llm_api_key.get_secret_value(),
        )
        docker(
            "exec",
            "-d",
            "--env",
            "LLM_BASE_URL",
            "--env",
            "LLM_API_KEY",
            names["agent"],
            PYTHON,
            "/app/evals/gateway.py",
            "--allow-paid-calls",
            "--budget-cny",
            "1",
            "--stage",
            "S09",
            "--port",
            "18264",
            "--ledger",
            "/app/var/acceptance/S09-budget.json",
            env=gateway,
        )
        api = start_api()
        handle = (PROJECT_ROOT / "var/logs/s09-browser-web.log").open("wb")
        handles.append(handle)
        web = subprocess.Popen(
            [
                shutil.which("node"),
                str(PROJECT_ROOT / "frontend/node_modules/vite/bin/vite.js"),
                "--host",
                "127.0.0.1",
                "--port",
                "5104",
                "--strictPort",
            ],
            cwd=PROJECT_ROOT / "frontend",
            env=environment,
            stdout=handle,
            stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        processes.append(web)
        wait_ready(BASE, web)
        with httpx.Client(
            base_url=BASE + "/api/v1",
            headers={"Origin": BASE},
            timeout=100,
            trust_env=False,
        ) as client:

            def post(path, body=None):
                response = client.post(
                    path, json=body, headers={"Idempotency-Key": str(uuid4())}
                )
                response.raise_for_status()
                return response.json()

            login = post(
                "/auth/login", {"username": "browser-owner", "password": password}
            )
            client.headers["X-CSRF-Token"] = login["csrf_token"]
            sid = post("/spaces", {"name": "S09 故障恢复验收空间"})["id"]
            seed = subprocess.run(
                [
                    sys.executable,
                    "scripts/seed.py",
                    "--space-id",
                    sid,
                    "--actor-username",
                    "browser-owner",
                    "--include-documents",
                ],
                env=environment,
                cwd=PROJECT_ROOT,
                capture_output=True,
                check=False,
                text=True,
                timeout=90,
            )
            assert seed.returncode == 0
            documents = json.loads(seed.stdout)["documents"]
            deadline = time.monotonic() + 180
            while True:
                versions = [
                    client.get(f"/spaces/{sid}/versions/{item['version_id']}").json()
                    for item in documents
                ]
                if all(item["index_status"] == "ready" for item in versions):
                    break
                assert not any(item["index_status"] == "failed" for item in versions)
                if time.monotonic() >= deadline:
                    raise TimeoutError("Real corpus indexing")
                time.sleep(0.5)
            before_issues = len(client.get(f"/spaces/{sid}/issues").json()["items"])
            pending = []
            task = "请为自建模拟系统 DemoShop v2.1 拟定一张领取接口幂等回归验证工单，交给我审阅。目的是验证现有规则，不要求证明线上故障；描述中明确这是待执行的模拟验证任务。先用幂等查资料（top_k=2），搜索领取工单（limit=1）并读取其中一张作为历史场景参考。按 v2.1 文档列出简洁测试步骤、预期结果和引用，历史 v1 工单只作测试灵感，不能声称 v2.1 已发生故障。查完这些来源即可拟定验证草稿。"
            for index in range(2):
                cid = post(
                    f"/spaces/{sid}/conversations",
                    {"title": f"S09 提交边界 {index + 1}"},
                )["id"]
                rid = post(
                    f"/conversations/{cid}/runs",
                    {"input": task, "agent_mode": "single", "product_version": "v2.1"},
                )["id"]
                value = wait_run(client, rid)
                pending.append(value)
                report["pending_runs"] = pending
                assert value["status"] == "waiting_approval", value.get("error")
            report["pending_runs"] = pending
            before_calls = len(json.loads(ledger.read_text("utf-8"))["requests"])
            report["cases"].append("two_real_tool_drafts_and_durable_interrupts")
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                context = browser.new_context(viewport={"width": 1440, "height": 1000})
                page = context.new_page()
                errors, streams = [], []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.on(
                    "request",
                    lambda request: (
                        streams.append(request.url)
                        if "/events?" in request.url
                        else None
                    ),
                )
                page.goto(BASE + "/login")
                page.get_by_label("用户名", exact=True).fill("browser-owner")
                page.get_by_label("密码", exact=True).fill(password)
                page.get_by_role("button", name="登录", exact=True).click()
                expect(
                    page.get_by_role("heading", name="我的空间", exact=True)
                ).to_be_visible()
                rid = pending[0]["id"]
                page.goto(BASE + f"/s/{sid}/runs/{rid}")
                expect(
                    page.get_by_role("button", name="批准并创建工单", exact=True)
                ).to_be_visible()
                context.set_offline(True)
                docker("restart", names["agent"])
                stop_owned(api)
                api = start_api()
                previous_streams = len(streams)
                context.set_offline(False)
                deadline = time.monotonic() + 20
                while len(streams) <= previous_streams and time.monotonic() < deadline:
                    page.wait_for_timeout(100)
                assert len(streams) > previous_streams
                report["cases"].append(
                    "browser_disconnect_reconnect_without_creating_run"
                )
                page.reload()
                expect(
                    page.get_by_role("button", name="批准并创建工单", exact=True)
                ).to_be_visible()
                after_restart = client.get("/runs/" + rid).json()
                assert (
                    after_restart["approval"]["payload_hash"]
                    == pending[0]["approval"]["payload_hash"]
                )
                assert after_restart["active_seconds"] == pending[0]["active_seconds"]
                report["cases"].append(
                    "waiting_api_worker_restart_same_hash_no_active_time"
                )
                docker("stop", names["dispatcher"], names["agent"])
                docker("stop", names["redis"])
                approval = after_restart["approval"]
                post(
                    f"/approvals/{approval['id']}/decision",
                    {
                        "decision": "approve",
                        "expected_revision": approval["draft_revision"],
                        "payload_hash": approval["payload_hash"],
                    },
                )
                rejected_publish = int(
                    helper(
                        "import asyncio; from devpilot.jobs.dispatcher import dispatch_once; "
                        "from devpilot.config import get_settings; from devpilot.db import load_models; "
                        "load_models(); print(asyncio.run(dispatch_once(get_settings())))"
                    )
                )
                assert rejected_publish == 0
                report["cases"].append(
                    "approval_commit_survives_real_broker_unavailable"
                )
                docker("start", names["redis"])
                crash(rid, 2, "before_issue_commit")
                interrupted = client.get("/runs/" + rid).json()
                interrupted_records = describe(rid)
                assert interrupted["status"] == "running"
                assert (
                    len(client.get(f"/spaces/{sid}/issues").json()["items"])
                    == before_issues
                )
                assert scan() == 1
                recovered = client.get("/runs/" + rid).json()
                assert (
                    recovered["status"] == "queued" and recovered["recovery_count"] == 1
                )
                report["faults"].append(
                    {
                        "injection": "os._exit_before_issue_commit",
                        "before": interrupted,
                        "after": recovered,
                        "process_exit": 86,
                        "database_before": interrupted_records,
                        "database_after": describe(rid),
                    }
                )
                # Publish three committed jobs, then delete only this private broker's queue lists.
                empty_sid = post("/spaces", {"name": "S09 队列丢失空资料空间"})["id"]
                cid = post(
                    f"/spaces/{empty_sid}/conversations", {"title": "固定问答投递丢失"}
                )["id"]
                rag_id = post(
                    f"/conversations/{cid}/runs",
                    {"input": "没有资料时的恢复检查", "agent_mode": "rag"},
                )["id"]
                uploaded = client.post(
                    f"/spaces/{empty_sid}/documents",
                    data={"title": "队列恢复资料", "product_version": "v1"},
                    files={
                        "file": (
                            "queue.md",
                            "# 队列恢复\n原文必须可定位。".encode(),
                            "text/markdown",
                        )
                    },
                    headers={"Idempotency-Key": str(uuid4())},
                )
                uploaded.raise_for_status()
                docker("pause", names["index"])
                published = int(
                    helper(
                        "import asyncio; from devpilot.jobs.dispatcher import dispatch_once; from devpilot.config import get_settings; from devpilot.db import load_models; load_models(); print(asyncio.run(dispatch_once(get_settings())))"
                    )
                )
                assert published >= 3
                deleted = docker(
                    "exec",
                    names["redis"],
                    "redis-cli",
                    "DEL",
                    linux["JOB_QUEUE_PREFIX"] + "agent",
                    linux["JOB_QUEUE_PREFIX"] + "index",
                )
                assert int(deleted.stdout.strip()) == 2
                assert scan() == 2
                index_recovered = int(
                    helper(
                        "import asyncio; from datetime import UTC,datetime,timedelta; from devpilot.jobs.recovery import recover_once; from devpilot.config import get_settings; from devpilot.db import load_models; load_models(); print(asyncio.run(recover_once(get_settings(),now=datetime.now(UTC)+timedelta(seconds=90))))"
                    )
                )
                assert index_recovered == 1
                docker("unpause", names["index"])
                docker("start", names["agent"], names["dispatcher"])
                completed = wait_run(client, rid)
                assert completed["status"] == "succeeded", completed.get("error")
                assert completed["recovery_count"] == 2
                assert wait_run(client, rag_id)["status"] == "succeeded"
                vid = uploaded.json()["version"]["id"]
                deadline = time.monotonic() + 90
                while (
                    client.get(f"/spaces/{empty_sid}/versions/{vid}").json()[
                        "index_status"
                    ]
                    != "ready"
                ):
                    if time.monotonic() > deadline:
                        raise TimeoutError("Index queue recovery")
                    time.sleep(0.4)
                report["cases"].append(
                    "published_approved_rag_and_index_queue_lists_deleted_then_recovered"
                )
                receipt = completed["result"]["issue_receipt"]
                expect(
                    page.get_by_role(
                        "link", name=receipt["issue_no"] + " · 查看工单", exact=True
                    )
                ).to_be_visible(timeout=20000)
                no_overflow(page)
                if capture:
                    page.get_by_role("region", name="本次问答结果").screenshot(
                        path=str(assets / "recovered-desktop.png")
                    )
                    page.screenshot(path=str(assets / "recovered-viewport-desktop.png"))
                page.set_viewport_size({"width": 390, "height": 844})
                no_overflow(page)
                if capture:
                    page.get_by_role("region", name="本次问答结果").screenshot(
                        path=str(assets / "recovered-mobile.png")
                    )
                    page.screenshot(path=str(assets / "recovered-viewport-mobile.png"))
                report["completed_run"] = completed
                report["completed_database"] = describe(rid)
                # Exit after the authoritative business commit and before checkpoint acknowledgment.
                docker("stop", names["dispatcher"], names["agent"])
                second = pending[1]
                approval = second["approval"]
                post(
                    f"/approvals/{approval['id']}/decision",
                    {
                        "decision": "approve",
                        "expected_revision": approval["draft_revision"],
                        "payload_hash": approval["payload_hash"],
                    },
                )
                jid = crash(second["id"], 2, "after_issue_commit")
                committed = client.get("/runs/" + second["id"]).json()
                assert committed["status"] == "succeeded"
                assert scan() == 0
                duplicate = docker(
                    "exec",
                    names["tools"],
                    PYTHON,
                    "/app/backend/tests/resilience/worker_process.py",
                    jid,
                    "2",
                )
                assert duplicate.returncode == 0
                final = client.get("/runs/" + second["id"]).json()
                assert (
                    final["result"]["issue_receipt"]
                    == committed["result"]["issue_receipt"]
                )
                assert (
                    len(client.get(f"/spaces/{sid}/issues").json()["items"])
                    == before_issues + 2
                )
                report["faults"].append(
                    {
                        "injection": "os._exit_after_issue_commit",
                        "before": committed,
                        "after": final,
                        "process_exit": 86,
                        "database_after": describe(second["id"]),
                    }
                )
                calls_after = len(json.loads(ledger.read_text("utf-8"))["requests"])
                assert calls_after == before_calls
                report["model_calls_during_recovery"] = calls_after - before_calls
                events = client.get(
                    f"/runs/{rid}/events?after_seq=0",
                    headers={"Last-Event-ID": str(completed["last_seq"] - 2)},
                )
                actual = [
                    int(line[4:])
                    for line in events.text.splitlines()
                    if line.startswith("id: ")
                ]
                assert actual == [completed["last_seq"] - 1, completed["last_seq"]]
                report["cases"].extend(
                    [
                        "linux_process_exit_both_sides_of_commit",
                        "duplicate_delivery_same_receipt",
                        "resume_zero_model_calls",
                        "last_event_id_precedence",
                        "browser_refresh_same_receipt",
                        "desktop_mobile_no_overflow",
                    ]
                )
                report["javascript_errors"], report["sse_request_count"] = (
                    errors,
                    len(streams),
                )
                assert not errors and len(streams) >= 2
                # Explicit response fixtures cover rare UI states; no model or business writes.
                fixture = json.loads(json.dumps(completed))
                fixture.update(
                    status="failed",
                    can_retry=True,
                    recoverable=True,
                    error="MODEL_TIMEOUT",
                    result=None,
                    approval=None,
                    input="界面状态夹具：模拟暂时中断后的同任务恢复入口。",
                    revision=completed["revision"] + 1000,
                )
                page.route(
                    "**/api/v1/runs/" + rid, lambda route: route.fulfill(json=fixture)
                )
                retry_keys = []

                def retry_fixture(route):
                    retry_keys.append(route.request.headers.get("idempotency-key"))
                    if len(retry_keys) == 1:
                        route.fulfill(
                            status=503,
                            json={
                                "error": {
                                    "code": "FIXTURE_UNAVAILABLE",
                                    "message": "界面夹具：暂时无法恢复，请重试。",
                                }
                            },
                        )
                    else:
                        route.fulfill(
                            json={
                                **fixture,
                                "status": "queued",
                                "can_retry": False,
                                "revision": fixture["revision"] + 1,
                            }
                        )

                page.route("**/api/v1/runs/" + rid + "/retry", retry_fixture)
                for kind in ("retry", "operator", "history"):
                    if kind == "operator":
                        fixture.update(
                            can_retry=False,
                            recoverable=False,
                            error="RECOVERY_REQUIRES_OPERATOR",
                        )
                    elif kind == "history":
                        fixture.update(
                            status="succeeded",
                            error=None,
                            input="界面状态夹具：早期进度过期，结果与回执保持可读。",
                            result=completed["result"],
                            history_truncated=True,
                            events_min_seq=5,
                        )
                    for width, height, suffix in [
                        (1440, 1000, "desktop"),
                        (390, 844, "mobile"),
                    ]:
                        page.set_viewport_size({"width": width, "height": height})
                        page.goto(BASE + f"/s/{sid}/runs/{rid}")
                        expect(
                            page.get_by_text(fixture["input"], exact=True)
                        ).to_be_visible()
                        if kind == "retry":
                            expect(
                                page.get_by_role(
                                    "button", name="恢复本次任务", exact=True
                                )
                            ).to_be_visible()
                        elif kind == "operator":
                            expect(
                                page.get_by_text(
                                    "旧执行者的状态尚未确认，请管理员检查后再恢复此任务。",
                                    exact=True,
                                )
                            ).to_be_visible()
                            expect(
                                page.get_by_role(
                                    "button", name="恢复本次任务", exact=True
                                )
                            ).to_have_count(0)
                        else:
                            expect(
                                page.get_by_text(
                                    "部分早期进度记录已过期，当前状态、结果和工单回执仍可查看。",
                                    exact=True,
                                )
                            ).to_be_visible()
                        no_overflow(page)
                        if capture:
                            page.screenshot(
                                path=str(assets / f"fixture-{kind}-{suffix}.png")
                            )
                    if kind == "retry":
                        page.get_by_role(
                            "button", name="恢复本次任务", exact=True
                        ).click()
                        expect(
                            page.get_by_role("alert").filter(has_text="界面夹具")
                        ).to_be_visible()
                        page.get_by_role(
                            "button", name="恢复本次任务", exact=True
                        ).click()
                        expect(
                            page.get_by_role("heading", name="排队中", exact=True)
                        ).to_be_visible()
                        assert len(retry_keys) == 2 and retry_keys[0] == retry_keys[1]
                report["ui_fixture_cases"] = [
                    "retry_network_failure_keeps_idempotency_key",
                    "operator_has_no_retry_action",
                    "history_gap_keeps_receipt",
                ]
                report["ui_fixture_business_writes"] = 0
                context.close()
                browser.close()
        report["passed"] = True
    except Exception as error:
        report["failure_type"] = type(error).__name__
        raise
    finally:
        for process in reversed(processes):
            stop_owned(process)
        for handle in handles:
            handle.close()
        for name in reversed(owned):
            label = docker(
                "inspect",
                "--format",
                '{{index .Config.Labels "devpilot.acceptance"}}',
                name,
                check=False,
            ).stdout.strip()
            if label == schema:
                docker("rm", "-f", name)
        run_async(schema_action(settings, schema, drop=True))
        run_async(cleanup_schema())
        uploads.cleanup()
        report.update(
            isolated_schema_removed=True,
            owned_containers_removed=True,
            finished_at=datetime.now(UTC).isoformat(),
            accelerated_stale_clock_seconds=90,
        )
        if ledger.exists():
            report["budget"] = json.loads(ledger.read_text("utf-8"))
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--docker-exe", required=True)
    parser.add_argument("--allow-paid-calls", action="store_true")
    parser.add_argument("--no-screenshots", action="store_true")
    parser.add_argument(
        "--report", type=Path, default=Path("docs/acceptance/S09-browser.json")
    )
    arguments = parser.parse_args()
    if not arguments.allow_paid_calls:
        parser.error(
            "Explicit authorization and the cumulative 1 CNY ledger are required"
        )
    acceptance(
        arguments.docker_exe, arguments.report, capture=not arguments.no_screenshots
    )
