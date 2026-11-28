"""Isolated S07 browser, real Linux single Agent and guarded tool execution."""

import argparse
import json
import os
import re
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
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.engine import make_url
from verify_s02_browser import (
    BASE,
    available,
    no_overflow,
    run_async,
    schema_action,
    sign_in,
    stop_owned,
    wait_ready,
)


async def clear_keys(prefix):
    redis = Redis.from_url(get_settings().redis_url.get_secret_value())
    try:
        keys = [key async for key in redis.scan_iter(match=prefix + ":*")]
        if keys:
            await redis.delete(*keys)
    finally:
        await redis.aclose()


async def drop_checkpoints(settings, schema):
    assert schema.startswith("s07_browser_") and len(schema) == 44
    engine = create_engine(settings)
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text(f'DROP SCHEMA IF EXISTS "{checkpoint_schema(schema)}" CASCADE')
            )
    finally:
        await engine.dispose()


def acceptance(
    docker_exe: str,
    report_path: Path,
    *,
    capture: bool,
):
    for port in (5103, 8103, 18263):
        available(port)
    settings = get_settings()
    schema = "s07_browser_" + uuid4().hex
    prefix = "devpilot:s07:" + schema
    password, token = secrets.token_urlsafe(24), secrets.token_urlsafe(32)
    slug = schema[-12:]
    names = {
        kind: "s07-" + kind + "-" + slug
        for kind in ["redis", "index", "agent", "dispatcher"]
    }
    parent = (PROJECT_ROOT / "var/uploads/.acceptance").resolve()
    assert parent.is_relative_to(PROJECT_ROOT.resolve())
    parent.mkdir(parents=True, exist_ok=True)
    uploads = tempfile.TemporaryDirectory(prefix="s07-browser-", dir=parent)
    assert Path(uploads.name).resolve().is_relative_to(parent)
    environment = os.environ.copy()
    environment.update(
        DATABASE_URL=make_url(settings.database_url.get_secret_value())
        .update_query_dict({"options": f"-csearch_path={schema}"})
        .render_as_string(hide_password=False),
        UPLOAD_ROOT=uploads.name,
        ALLOWED_ORIGINS=BASE,
        COOKIE_SECURE="false",
        APP_ENV="test",
        AUTH_RATE_PREFIX=prefix,
        RETRIEVAL_CACHE_PREFIX=prefix + ":retrieval:",
        JOB_QUEUE_PREFIX=prefix + ":queue:",
        LLM_BASE_URL="http://127.0.0.1:18263",
        LLM_API_KEY=token,
        LLM_MAX_RETRIES="0",
        RAG_MAX_OUTPUT_TOKENS="1200",
        DEVPILOT_BROWSER_PASSWORD=password,
        DEVPILOT_EVAL_GATEWAY_TOKEN=token,
    )
    linux = environment.copy()
    linux.update(
        DATABASE_URL=make_url(environment["DATABASE_URL"])
        .set(host="postgres", port=5432)
        .render_as_string(hide_password=False),
        REDIS_URL="redis://" + names["redis"] + ":6379/0",
        UPLOAD_ROOT="/app/var/uploads/.acceptance/" + Path(uploads.name).name,
    )
    owned = []
    processes = []
    handles = []
    ledger = PROJECT_ROOT / "var/acceptance/S07-budget.json"
    assets = PROJECT_ROOT / "docs/acceptance/S07-assets"
    assets.mkdir(parents=True, exist_ok=True)
    report = {
        "stage": "S07",
        "started_at": datetime.now(UTC).isoformat(),
        "passed": False,
        "runtime": "host API/Vite; Linux Celery index/agent/Dispatcher; guarded official DeepSeek",
        "cases": [],
        "sample": "isolated self-authored simulation",
        "budget_limit_cny": 1,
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
            raise RuntimeError("S07 Docker operation failed: " + str(args[:2]))
        return value.stdout.strip()

    def start_container(kind, service, extra=()):
        docker(
            "compose",
            "run",
            "-d",
            "--no-deps",
            "--name",
            names[kind],
            "--label",
            "devpilot.acceptance=" + schema,
            *extra,
            *[
                part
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
                    "RAG_MAX_OUTPUT_TOKENS",
                    "DEVPILOT_EVAL_GATEWAY_TOKEN",
                    "AUTH_RATE_PREFIX",
                    "RETRIEVAL_CACHE_PREFIX",
                    "JOB_QUEUE_PREFIX",
                }
                for part in ("--env", key)
            ],
            service,
            env=linux,
        )
        owned.append(names[kind])

    def wait_run(client, rid):
        deadline = time.monotonic() + 150
        while time.monotonic() < deadline:
            value = client.get("/runs/" + rid).json()
            if value.get("status") not in {"queued", "running"}:
                return value
            time.sleep(0.3)
        raise TimeoutError("Real RAG worker did not finish")

    run_async(schema_action(settings, schema))
    try:
        config = Config(str(PROJECT_ROOT / "backend/alembic.ini"))
        config.attributes["database_url"] = environment["DATABASE_URL"]
        command.upgrade(config, "head")
        command.check(config)
        isolated_settings = settings.model_copy(
            update={"database_url": SecretStr(environment["DATABASE_URL"])}
        )
        run_async(initialize_checkpoints(isolated_settings))
        for username in ["browser-owner", "browser-viewer"]:
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "devpilot.cli",
                    "account",
                    "create",
                    username,
                    "--password-env",
                    "DEVPILOT_BROWSER_PASSWORD",
                ],
                env=environment,
                cwd=PROJECT_ROOT,
                capture_output=True,
                check=False,
                timeout=30,
            )
            if result.returncode:
                raise RuntimeError("S07 acceptance account creation failed")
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
        start_container("index", "worker-index")
        start_container("dispatcher", "dispatcher")
        start_container(
            "agent",
            "worker-agent",
            (
                "--publish",
                "127.0.0.1:18263:18263",
                "--volume",
                str(PROJECT_ROOT / "var/acceptance") + ":/app/var/acceptance",
            ),
        )
        gateway = linux.copy()
        gateway.update(
            LLM_API_KEY=settings.llm_api_key.get_secret_value(),
            LLM_BASE_URL="https://api.deepseek.com",
        )
        docker(
            "exec",
            "-d",
            "--env",
            "LLM_API_KEY",
            "--env",
            "LLM_BASE_URL",
            names["agent"],
            "/app/backend/.venv/bin/python",
            "/app/evals/gateway.py",
            "--allow-paid-calls",
            "--budget-cny",
            "1",
            "--ledger",
            "/app/var/acceptance/S07-budget.json",
            "--stage",
            "S07",
            env=gateway,
        )
        for name, args, cwd in [
            (
                "api",
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "devpilot.main:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    "8103",
                    *(
                        ["--loop", "asyncio:SelectorEventLoop"]
                        if sys.platform == "win32"
                        else []
                    ),
                ],
                PROJECT_ROOT,
            ),
            (
                "web",
                [
                    shutil.which("node") or "node",
                    str(PROJECT_ROOT / "frontend/node_modules/vite/bin/vite.js"),
                    "--host",
                    "127.0.0.1",
                    "--port",
                    "5103",
                    "--strictPort",
                ],
                PROJECT_ROOT / "frontend",
            ),
        ]:
            handle = (PROJECT_ROOT / f"var/logs/s07-browser-{name}.log").open("wb")
            handles.append(handle)
            processes.append(
                subprocess.Popen(
                    args,
                    cwd=cwd,
                    env=environment,
                    stdout=handle,
                    stderr=subprocess.STDOUT,
                    creationflags=subprocess.CREATE_NO_WINDOW
                    if sys.platform == "win32"
                    else 0,
                )
            )
        wait_ready(BASE + "/api/v1/health/ready", processes[0])
        wait_ready(BASE, processes[1])
        with httpx.Client(
            base_url=BASE + "/api/v1",
            headers={"Origin": BASE},
            timeout=100,
            trust_env=False,
        ) as client:
            deadline = time.monotonic() + 30
            while True:
                try:
                    if (
                        httpx.get(
                            "http://127.0.0.1:18263/health", trust_env=False
                        ).status_code
                        == 200
                    ):
                        break
                except httpx.HTTPError:
                    pass
                if time.monotonic() > deadline:
                    raise TimeoutError("Budget gateway unavailable")
                time.sleep(0.3)
            login = client.post(
                "/auth/login", json={"username": "browser-owner", "password": password}
            )
            login.raise_for_status()
            client.headers["X-CSRF-Token"] = login.json()["csrf_token"]
            response = client.post(
                "/spaces",
                json={"name": "S07 隔离验收空间"},
                headers={"Idempotency-Key": str(uuid4())},
            )
            response.raise_for_status()
            sid = response.json()["id"]
            client.post(
                f"/spaces/{sid}/members",
                json={"username": "browser-viewer", "role": "viewer"},
                headers={"Idempotency-Key": str(uuid4())},
            ).raise_for_status()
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
            if seed.returncode:
                raise RuntimeError("Frozen corpus import failed")
            seeded = json.loads(seed.stdout)
            deadline = time.monotonic() + 150
            while True:
                versions = [
                    client.get(f"/spaces/{sid}/versions/{item['version_id']}").json()
                    for item in seeded["documents"]
                ]
                if all(item["index_status"] == "ready" for item in versions):
                    break
                if any(item["index_status"] == "failed" for item in versions):
                    raise RuntimeError("Real corpus indexing failed")
                if time.monotonic() > deadline:
                    raise TimeoutError("Real corpus indexing timed out")
                time.sleep(0.5)
            report["cases"].append("frozen_14_sources_real_cpu_indexing")

            def issue_state(items):
                return [
                    {k: v for k, v in item.items() if k != "observed_at"}
                    for item in items
                ]

            before_issues = client.get(f"/spaces/{sid}/issues").json()["items"]
            report["original_issue_count"] = len(before_issues)
            task = "根据 DemoShop v2.1 领取规范和历史缺陷分析重复领取。请实际先查资料，再搜索并读取相关工单，给出有引用的分析，拟一张含复现步骤和验收标准的修复工单草稿。"
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                context = browser.new_context(viewport={"width": 1440, "height": 1000})
                page = context.new_page()
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                sign_in(page, "browser-owner", password)
                page.goto(BASE + f"/s/{sid}/workspace")
                page.get_by_label("处理方式", exact=True).select_option("single")
                page.get_by_label("业务版本", exact=True).fill("v2.1")
                page.get_by_label("本次问题", exact=True).fill(task)
                page.get_by_role("button", name="发送问题", exact=True).click()
                expect(page).to_have_url(re.compile(r"run="), timeout=30000)
                rid = page.url.split("run=")[1].split("&")[0]
                run = wait_run(client, rid)
                report["primary_run"] = run
                assert run["status"] == "succeeded", run["error"]
                assert run["result"]["issue_draft"]
                names_used = [item["name"] for item in run["tool_observations"]]
                assert {
                    "search_knowledge",
                    "search_issues",
                    "get_issue",
                    "propose_issue",
                } <= set(names_used)
                assert names_used.index("search_knowledge") < names_used.index(
                    "get_issue"
                )
                assert issue_state(
                    client.get(f"/spaces/{sid}/issues").json()["items"]
                ) == issue_state(before_issues)
                expect(
                    page.get_by_role("heading", name="工单草稿候选", exact=True)
                ).to_be_visible(timeout=15000)
                page.reload()
                expect(
                    page.get_by_role("heading", name="工单草稿候选", exact=True)
                ).to_be_visible()
                no_overflow(page)
                if capture:
                    page.screenshot(
                        path=str(assets / "workspace-desktop.png"), full_page=True
                    )
                page.get_by_text("处理记录（", exact=False).click()
                expect(
                    page.get_by_role("heading", name="工具观察", exact=True)
                ).to_be_visible()
                page.get_by_role(
                    "heading", name="工具观察", exact=True
                ).scroll_into_view_if_needed()
                if capture:
                    page.screenshot(
                        path=str(assets / "tools-desktop.png"), full_page=False
                    )
                sources = []
                for evidence in run["evidence"]:
                    value = client.get(f"/runs/{rid}/evidence/{evidence['id']}").json()
                    sources.append(value)
                issue_source = next(
                    item
                    for item in sources
                    if (item.get("source") or {}).get("kind") == "issue"
                )
                report["primary_sources"] = sources
                source_button = page.get_by_role(
                    "button", name="查看来源 " + issue_source["label"], exact=True
                )
                source_button.click()
                expect(page.get_by_role("dialog")).to_be_visible()
                expect(
                    page.get_by_role("link", name="查看当前工单", exact=True)
                ).to_be_visible()
                if capture:
                    page.screenshot(
                        path=str(assets / "issue-evidence-desktop.png"), full_page=False
                    )
                page.keyboard.press("Escape")
                expect(page.get_by_role("dialog")).not_to_be_visible()
                expect(source_button).to_be_focused()
                page.set_viewport_size({"width": 390, "height": 844})
                page.get_by_role(
                    "heading", name="工单草稿候选", exact=True
                ).scroll_into_view_if_needed()
                no_overflow(page)
                if capture:
                    page.screenshot(
                        path=str(assets / "candidate-mobile.png"), full_page=False
                    )
                source_button.click()
                expect(
                    page.get_by_role("link", name="查看当前工单", exact=True)
                ).to_be_visible()
                no_overflow(page)
                if capture:
                    page.screenshot(
                        path=str(assets / "issue-evidence-mobile.png"), full_page=False
                    )
                page.keyboard.press("Escape")
                report["javascript_errors"] = len(errors)
                assert not errors, errors
                context.close()
                browser.close()
            report["cases"].extend(
                [
                    "native_model_tools_in_order",
                    "validated_candidate_without_issue_write",
                    "persistent_private_browser_history",
                    "desktop_mobile_and_evidence_focus",
                ]
            )
            from devpilot.agent.checkpoints import inspect_checkpoint

            checkpoint = run_async(inspect_checkpoint(isolated_settings, rid))
            assert checkpoint["channel_values"]["analysis_result"]["issue_draft"]
            report["checkpoint"] = {
                "id": checkpoint["id"],
                "thread_id": rid,
                "state_saved": True,
                "runtime_context_not_serialized": "RunExecutionContext"
                not in json.dumps(checkpoint, default=str),
            }
            assert report["checkpoint"]["runtime_context_not_serialized"]
            report["cases"].append("real_postgresql_checkpoint_new_connection")
            with httpx.Client(
                base_url=BASE + "/api/v1", headers={"Origin": BASE}, trust_env=False
            ) as viewer:
                viewer.post(
                    "/auth/login",
                    json={"username": "browser-viewer", "password": password},
                ).raise_for_status()
                assert viewer.get("/runs/" + rid).status_code == 404
            report["cases"].append("private_run_scope")
            # A real tool-based missing-source task uses an empty product-version manifest.
            cid = run["conversation_id"]
            missing = client.post(
                f"/conversations/{cid}/runs",
                json={
                    "input": "请仅根据 not-documented 版本的资料，说明 QUANTUM-REFUND-Z99 空中退款的有效期；无相关来源时明确资料不足。",
                    "product_version": "not-documented",
                    "agent_mode": "single",
                },
                headers={"Idempotency-Key": str(uuid4())},
            )
            missing.raise_for_status()
            missing_run = wait_run(client, missing.json()["id"])
            report["missing_source_run"] = missing_run
            assert (
                missing_run["status"] == "succeeded"
                and missing_run["result"]["status"] == "insufficient_evidence"
            )
            assert issue_state(
                client.get(f"/spaces/{sid}/issues").json()["items"]
            ) == issue_state(before_issues)
            report["cases"].append("real_model_insufficient_sources_no_write")
        report["budget"] = json.loads(ledger.read_text(encoding="utf-8"))
        assert report["budget"]["committed_upper_cny"] <= 1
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
            )
            if label == schema:
                docker("rm", "-f", name)
        run_async(clear_keys(prefix))
        run_async(schema_action(settings, schema, drop=True))
        run_async(drop_checkpoints(settings, schema))
        uploads.cleanup()
        report.update(
            isolated_schema_removed=True,
            owned_linux_containers_removed=True,
            isolated_uploads_removed=True,
            finished_at=datetime.now(UTC).isoformat(),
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
        "--report", type=Path, default=Path("docs/acceptance/S07-browser.json")
    )
    args = parser.parse_args()
    if not args.allow_paid_calls:
        parser.error("Explicit paid authorization and the 1 CNY ledger are required")
    acceptance(
        args.docker_exe,
        args.report,
        capture=not args.no_screenshots,
    )
