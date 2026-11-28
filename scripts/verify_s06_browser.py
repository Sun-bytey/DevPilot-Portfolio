"""Isolated S06 browser, real Linux RAG worker and guarded development baseline."""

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
from devpilot.config import PROJECT_ROOT, get_settings
from playwright.sync_api import expect, sync_playwright
from redis.asyncio import Redis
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


def acceptance(
    docker_exe: str,
    report_path: Path,
    *,
    baseline: bool,
    capture: bool,
    sample_ids: list[str] | None = None,
):
    for port in (5103, 8103, 18263):
        available(port)
    settings = get_settings()
    schema = "s06_browser_" + uuid4().hex
    prefix = "devpilot:s06:" + schema
    password, token = secrets.token_urlsafe(24), secrets.token_urlsafe(32)
    slug = schema[-12:]
    names = {
        kind: "s06-" + kind + "-" + slug
        for kind in ["redis", "index", "agent", "dispatcher"]
    }
    parent = (PROJECT_ROOT / "var/uploads/.acceptance").resolve()
    assert parent.is_relative_to(PROJECT_ROOT.resolve())
    parent.mkdir(parents=True, exist_ok=True)
    uploads = tempfile.TemporaryDirectory(prefix="s06-browser-", dir=parent)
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
    ledger = PROJECT_ROOT / "var/acceptance/S06-budget.json"
    assets = PROJECT_ROOT / "docs/acceptance/S06-assets"
    assets.mkdir(parents=True, exist_ok=True)
    report = {
        "stage": "S06",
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
            raise RuntimeError("S06 Docker operation failed: " + str(args[:2]))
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
                raise RuntimeError("S06 acceptance account creation failed")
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
            "/app/var/acceptance/S06-budget.json",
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
            handle = (PROJECT_ROOT / f"var/logs/s06-browser-{name}.log").open("wb")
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
                json={"name": "S06 隔离验收空间"},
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
            source = (
                b"# TRACE-S06-ONLY\n\nTRACE-S06-ONLY operation expiry is 24 hours.\n"
            )
            uploaded = client.post(
                f"/spaces/{sid}/documents",
                files={"file": ("browser-trace.md", source, "text/markdown")},
                data={
                    "title": "S06 自编浏览器追踪规则",
                    "applicable_versions": '["browser-only"]',
                },
                headers={"Idempotency-Key": str(uuid4())},
            )
            uploaded.raise_for_status()
            fixture = uploaded.json()
            did = fixture["document"]["id"]
            deadline = time.monotonic() + 60
            while (
                client.get(f"/spaces/{sid}/versions/{fixture['version']['id']}").json()[
                    "index_status"
                ]
                != "ready"
            ):
                if time.monotonic() > deadline:
                    raise TimeoutError("Browser fixture indexing timed out")
                time.sleep(0.3)
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                context = browser.new_context(viewport={"width": 1440, "height": 1000})
                page = context.new_page()
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                sign_in(page, "browser-owner", password)
                page.goto(BASE + f"/s/{sid}/workspace")
                page.get_by_label("本次问题", exact=True).fill(
                    "TRACE-S06-ONLY operation expiry 是多少小时？"
                )
                page.get_by_label("业务版本", exact=True).fill("browser-only")
                page.get_by_role("button", name="发送问题", exact=True).click()
                expect(
                    page.get_by_role("heading", name="已完成", exact=True)
                ).to_be_visible(timeout=150000)
                expect(
                    page.get_by_role("button", name="查看证据 E1", exact=True).first
                ).to_be_visible()
                first_url = page.url
                rid = first_url.split("run=")[1].split("&")[0]
                old = client.get("/runs/" + rid).json()
                assert old["status"] == "succeeded" and old["result"]["citations"]
                no_overflow(page)
                if capture:
                    page.screenshot(
                        path=str(assets / "workspace-desktop.png"), full_page=True
                    )
                page.get_by_role("button", name="查看证据 E1", exact=True).first.click()
                expect(page.get_by_role("dialog")).to_be_visible()
                expect(
                    page.get_by_text("S06 自编浏览器追踪规则", exact=True)
                ).to_be_visible()
                if capture:
                    page.screenshot(
                        path=str(assets / "evidence-desktop.png"), full_page=False
                    )
                page.get_by_role("button", name="关闭证据").click()
                expect(
                    page.get_by_role("button", name="查看证据 E1", exact=True).first
                ).to_be_focused()
                page.set_viewport_size({"width": 390, "height": 844})
                no_overflow(page)
                if capture:
                    page.screenshot(
                        path=str(assets / "workspace-mobile.png"), full_page=True
                    )
                page.get_by_role("button", name="查看证据 E1", exact=True).first.click()
                expect(page.get_by_role("dialog")).to_be_visible()
                expect(
                    page.get_by_text("S06 自编浏览器追踪规则", exact=True)
                ).to_be_visible()
                no_overflow(page)
                if capture:
                    page.screenshot(
                        path=str(assets / "evidence-mobile.png"), full_page=False
                    )
                page.keyboard.press("Escape")
                expect(page.get_by_role("dialog")).not_to_be_visible()
                expect(
                    page.get_by_role("button", name="查看证据 E1", exact=True).first
                ).to_be_focused()
                page.reload()
                expect(
                    page.get_by_role("heading", name="已完成", exact=True)
                ).to_be_visible(timeout=15000)
                report["cases"].append(
                    "real_linux_rag_answer_private_persistence_and_citation_drawer"
                )
                newer = client.post(
                    f"/spaces/{sid}/documents/{did}/versions",
                    files={
                        "file": (
                            "browser-trace-v2.md",
                            source.replace(b"24", b"48"),
                            "text/markdown",
                        )
                    },
                    data={"applicable_versions": '["browser-only"]'},
                    headers={"Idempotency-Key": str(uuid4())},
                )
                newer.raise_for_status()
                vid = newer.json()["version"]["id"]
                deadline = time.monotonic() + 60
                while (
                    client.get(f"/spaces/{sid}/versions/{vid}").json()["index_status"]
                    != "ready"
                ):
                    if time.monotonic() > deadline:
                        raise TimeoutError("Updated fixture did not index")
                    time.sleep(0.3)
                page.get_by_label("本次问题", exact=True).fill(
                    "TRACE-S06-ONLY operation expiry 现在是多少小时？"
                )
                page.get_by_label("业务版本", exact=True).fill("browser-only")
                page.get_by_role("button", name="发送问题", exact=True).click()
                expect(page).not_to_have_url(first_url, timeout=15000)
                expect(
                    page.get_by_role("heading", name="已完成", exact=True)
                ).to_be_visible(timeout=150000)
                second_rid = page.url.split("run=")[1].split("&")[0]
                second = wait_run(client, second_rid)
                assert (
                    second["status"] == "succeeded"
                    and vid in second["corpus_manifest"]["version_ids"]
                )
                assert (
                    fixture["version"]["id"]
                    in client.get("/runs/" + rid).json()["corpus_manifest"][
                        "version_ids"
                    ]
                )
                assert client.get("/runs/" + rid).json()["corpus_changed"]
                report["cases"].append("new_run_new_manifest_old_run_version_baseline")
                viewer = browser.new_context()
                viewer_page = viewer.new_page()
                sign_in(viewer_page, "browser-viewer", password)
                viewer_page.goto(BASE + f"/s/{sid}/runs/{rid}")
                expect(viewer_page.get_by_role("alert")).to_be_visible(timeout=10000)
                assert (
                    viewer_page.get_by_text(
                        old["result"]["summary"], exact=True
                    ).count()
                    == 0
                )
                report["cases"].append("viewer_cannot_read_another_users_run")
                viewer.close()
                current_doc = client.get(f"/spaces/{sid}/documents/{did}").json()
                client.delete(
                    f"/spaces/{sid}/documents/{did}",
                    params={"expected_revision": current_doc["revision"]},
                ).raise_for_status()
                page.goto(first_url)
                expect(
                    page.get_by_text(
                        "引用来源已删除或不可访问，回答正文已隐藏。", exact=True
                    )
                ).to_be_visible(timeout=10000)
                report["cases"].append("deleted_source_hides_answer_and_evidence")
                page.goto(BASE + f"/s/{sid}/search")
                page.get_by_label("搜索问题", exact=True).fill("INCIDENT-CLAIM-002")
                page.get_by_label("业务版本", exact=True).fill("v2.1")
                page.get_by_role("button", name="搜索资料", exact=True).click()
                expect(
                    page.get_by_role("heading", name="搜索结果", exact=False)
                ).to_be_visible(timeout=60000)
                no_overflow(page)
                if capture:
                    page.screenshot(
                        path=str(assets / "search-mobile.png"), full_page=True
                    )
                report["cases"].append("hybrid_search_physical_pdf_sources")
                report["javascript_errors"] = len(errors)
                assert not errors
                context.close()
                browser.close()
            client.post("/auth/logout")
        if baseline:
            evaluation_env = environment.copy()
            evaluation_env["DEVPILOT_TEST_ACCOUNT_PASSWORD"] = password
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "evals.run",
                    "--allow-paid-calls",
                    "--space-id",
                    sid,
                    "--username",
                    "browser-owner",
                    "--budget-ledger",
                    str(ledger),
                    "--report",
                    "docs/acceptance/S06-targeted.json"
                    if sample_ids
                    else "docs/acceptance/S06-baseline.json",
                    *(["--sample-ids", *sample_ids] if sample_ids else []),
                ],
                env=evaluation_env,
                cwd=PROJECT_ROOT,
                capture_output=True,
                check=False,
                text=True,
                timeout=3600,
            )
            (PROJECT_ROOT / "var/logs/S06-baseline.log").write_text(
                result.stdout + result.stderr, encoding="utf-8"
            )
            if result.returncode:
                raise RuntimeError(
                    "Development baseline failed; inspect local baseline progress"
                )
            report["cases"].append(
                "development_targeted_recheck"
                if sample_ids
                else "frozen_40_question_development_baseline"
            )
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
        uploads.cleanup()
        report.update(
            isolated_schema_removed=True,
            owned_linux_containers_removed=True,
            isolated_uploads_removed=True,
            finished_at=datetime.now(UTC).isoformat(),
        )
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
    parser.add_argument("--skip-baseline", action="store_true")
    parser.add_argument("--no-screenshots", action="store_true")
    parser.add_argument("--sample-ids", nargs="+")
    parser.add_argument(
        "--report", type=Path, default=Path("docs/acceptance/S06-browser.json")
    )
    args = parser.parse_args()
    if not args.allow_paid_calls:
        parser.error("Explicit paid authorization and the 1 CNY ledger are required")
    acceptance(
        args.docker_exe,
        args.report,
        baseline=not args.skip_baseline,
        capture=not args.no_screenshots,
        sample_ids=args.sample_ids,
    )
