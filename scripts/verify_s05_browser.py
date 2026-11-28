"""Verify S05 UI against isolated accounts, schema and real API/Vite."""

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
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
from alembic import command
from alembic.config import Config
from devpilot.config import PROJECT_ROOT, get_settings
from devpilot.db import create_engine
from devpilot.jobs.recovery import recover_once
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


async def clear_rate_keys(prefix: str) -> None:
    client = Redis.from_url(get_settings().redis_url.get_secret_value())
    try:
        keys = [key async for key in client.scan_iter(match=prefix + ":*")]
        if keys:
            await client.delete(*keys)
    finally:
        await client.aclose()


def acceptance(
    report_path: Path,
    docker_exe: str,
    *,
    capture: bool = True,
    container_web: bool = False,
) -> None:
    for port in (5103, 8103):
        available(port)
    settings = get_settings()
    schema = "s05_browser_" + uuid4().hex
    prefix = "devpilot:s05:browser:" + schema
    upload_parent = (PROJECT_ROOT / "var/uploads/.acceptance").resolve()
    assert upload_parent.is_relative_to(PROJECT_ROOT.resolve())
    upload_parent.mkdir(parents=True, exist_ok=True)
    uploads = tempfile.TemporaryDirectory(prefix="s05-browser-", dir=upload_parent)
    assert Path(uploads.name).resolve().is_relative_to(upload_parent)
    password = secrets.token_urlsafe(24)
    environment = os.environ.copy()
    environment.update(
        DATABASE_URL=make_url(settings.database_url.get_secret_value())
        .update_query_dict({"options": f"-csearch_path={schema}"})
        .render_as_string(hide_password=False),
        ALLOWED_ORIGINS=BASE,
        COOKIE_SECURE="false",
        UPLOAD_ROOT=uploads.name,
        AUTH_RATE_PREFIX=prefix,
        DEVPILOT_BROWSER_PASSWORD=password,
    )
    queue_prefix = "devpilot:s05:queue:" + schema + ":"
    names = {
        key: "devpilot-s05-" + key + "-" + schema[-12:]
        for key in ("redis", "index", "dispatcher", "api", "web")
    }
    owned = []
    linux = environment.copy()
    linux.update(
        DATABASE_URL=make_url(environment["DATABASE_URL"])
        .set(host="postgres", port=5432)
        .render_as_string(hide_password=False),
        REDIS_URL="redis://" + names["redis"] + ":6379/0",
        JOB_QUEUE_PREFIX=queue_prefix,
        UPLOAD_ROOT="/app/var/uploads/.acceptance/" + Path(uploads.name).name,
        INDEX_BATCH_SIZE="1",
    )

    def docker(*args, env=None, check=True):
        result = subprocess.run(
            [docker_exe, "--context", "desktop-linux", *args],
            cwd=PROJECT_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=check,
            timeout=180,
        )
        return (
            result.stdout + (result.stderr if args and args[0] == "logs" else "")
        ).strip()

    def start_worker():
        docker(
            "compose",
            "--project-name",
            "devpilot",
            "run",
            "-d",
            "--no-deps",
            "--name",
            names["index"],
            "--label",
            "devpilot.acceptance=" + schema,
            *[
                item
                for key in (
                    "DATABASE_URL",
                    "REDIS_URL",
                    "JOB_QUEUE_PREFIX",
                    "UPLOAD_ROOT",
                    "INDEX_BATCH_SIZE",
                )
                for item in ("--env", key)
            ],
            "worker-index",
            env=linux,
        )
        if names["index"] not in owned:
            owned.append(names["index"])

    report: dict = {
        "started_at": datetime.now(UTC).isoformat(),
        "stage": "S05",
        "sample": "isolated self-authored test data",
        "cases": [],
        "paid_model_calls": 0,
    }
    processes: list[subprocess.Popen] = []
    handles = []
    pictures = PROJECT_ROOT / "docs/acceptance/S05-assets"
    pictures.mkdir(parents=True, exist_ok=True)
    run_async(schema_action(settings, schema))
    try:
        config = Config(str(PROJECT_ROOT / "backend/alembic.ini"))
        config.attributes["database_url"] = environment["DATABASE_URL"]
        command.upgrade(config, "head")
        for name in ("browser-owner", "browser-viewer", "browser-outsider"):
            subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "devpilot.cli",
                    "account",
                    "create",
                    name,
                    "--password-env",
                    "DEVPILOT_BROWSER_PASSWORD",
                ],
                env=environment,
                capture_output=True,
                check=True,
                timeout=30,
            )
        environment.pop("DEVPILOT_BROWSER_PASSWORD")
        if not container_web:
            for name, args, cwd in (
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
            ):
                handle = (PROJECT_ROOT / f"var/logs/s05-browser-{name}.log").open("wb")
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
        deadline = time.monotonic() + 15
        while (
            docker("exec", names["redis"], "redis-cli", "ping", check=False) != "PONG"
        ):
            if time.monotonic() > deadline:
                raise RuntimeError("Isolated Redis did not become ready")
            time.sleep(0.2)
        start_worker()
        docker(
            "compose",
            "--project-name",
            "devpilot",
            "run",
            "-d",
            "--no-deps",
            "--name",
            names["dispatcher"],
            "--label",
            "devpilot.acceptance=" + schema,
            *[
                item
                for key in (
                    "DATABASE_URL",
                    "REDIS_URL",
                    "JOB_QUEUE_PREFIX",
                    "UPLOAD_ROOT",
                )
                for item in ("--env", key)
            ],
            "dispatcher",
            env=linux,
        )
        owned.append(names["dispatcher"])
        if container_web:
            for service in ("api", "web"):
                options = ["--use-aliases", "--service-ports"]
                if service == "api":
                    options += [
                        item
                        for key in (
                            "DATABASE_URL",
                            "REDIS_URL",
                            "JOB_QUEUE_PREFIX",
                            "UPLOAD_ROOT",
                            "ALLOWED_ORIGINS",
                            "AUTH_RATE_PREFIX",
                        )
                        for item in ("--env", key)
                    ]
                docker(
                    "compose",
                    "--project-name",
                    "devpilot",
                    "run",
                    "-d",
                    "--no-deps",
                    "--name",
                    names[service],
                    "--label",
                    "devpilot.acceptance=" + schema,
                    *options,
                    service,
                    env=linux,
                )
                owned.append(names[service])
            deadline = time.monotonic() + 60
            with httpx.Client(timeout=3, trust_env=False) as client:
                while True:
                    try:
                        if client.get(BASE + "/api/v1/health/ready").status_code == 200:
                            break
                    except httpx.HTTPError:
                        pass
                    if time.monotonic() > deadline:
                        raise RuntimeError(
                            "Isolated container API/Web readiness timeout"
                        )
                    time.sleep(0.25)
        report["web_runtime"] = (
            "nginx_linux_api" if container_web else "vite_windows_api"
        )
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(
                    viewport={"width": 1440, "height": 1080}, accept_downloads=True
                )
                errors = []
                page.on("pageerror", lambda error: errors.append(type(error).__name__))
                sign_in(page, "browser-owner", password)
                page.get_by_role("button", name="创建空间", exact=True).click()
                page.get_by_label("空间名称", exact=True).fill("DemoShop 资料索引")
                page.get_by_role("button", name="确认创建", exact=True).click()
                expect(
                    page.get_by_role("heading", name="DemoShop 资料索引", exact=True)
                ).to_be_visible()
                sid = page.url.split("/s/")[1].split("/")[0]
                page.get_by_label("已有账号的用户名", exact=True).fill("browser-viewer")
                page.get_by_label("空间角色", exact=True).select_option("viewer")
                page.get_by_role("button", name="添加成员", exact=True).click()
                expect(page.get_by_role("status")).to_contain_text("成员已添加")
                page.goto(BASE + f"/s/{sid}/knowledge")
                expect(
                    page.get_by_text(
                        "还没有资料，上传一份规范或排障手册开始积累。", exact=True
                    )
                ).to_be_visible()

                def save(filename, tag, title=None):
                    page.get_by_role(
                        "button", name="上传资料" if title else "上传新版本", exact=True
                    ).click()
                    if title:
                        page.get_by_label("资料标题", exact=True).fill(title)
                    page.get_by_label("原文文件", exact=True).set_input_files(filename)
                    page.get_by_label("适用业务版本", exact=True).fill(tag)
                    with page.expect_response(
                        lambda response: (
                            response.request.method == "POST"
                            and "/documents" in response.url
                        )
                    ) as response:
                        page.get_by_role("button", name="保存原文", exact=True).click()
                    assert response.value.status == 202
                    return response.value.json()

                def row(number):
                    return page.locator(".document-versions > li").filter(
                        has=page.get_by_text(f"版本 {number}", exact=True)
                    )

                def ready(number):
                    expect(row(number).locator(".badge")).to_have_text(
                        re.compile("可检索|处理失败"), timeout=180000
                    )
                    expect(row(number).locator(".badge")).to_have_text("可检索")
                    expect(
                        row(number).get_by_text("当前检索版本", exact=True)
                    ).to_be_visible()
                    expect(row(number).get_by_role("progressbar")).to_be_visible()

                documents = PROJECT_ROOT / "samples/documents"
                first = save(documents / "claims-v2.md", "v2", "DemoShop 领取接口规范")
                ready(1)
                markdown_url = page.url
                report["cases"].append("real_cpu_embedding_upload_to_ready")
                docker("stop", "--time", "1", names["redis"])
                save(documents / "claims-v2.1.md", "v2.1")
                expect(row(2).locator(".badge")).to_have_text("等待处理")
                current = page.request.get(
                    BASE + f"/api/v1/spaces/{sid}/documents/{first['document']['id']}"
                ).json()
                assert current["current_version_id"] == first["version"]["id"]
                row(2).get_by_text("处理详情", exact=True).click()
                expect(row(2)).to_contain_text("BROKER_UNAVAILABLE", timeout=45000)
                page.route("**/api/v1/spaces/*/versions/*", lambda route: route.abort())
                expect(
                    page.get_by_text(
                        "状态暂时无法更新，将自动重试，也可以手动刷新。", exact=True
                    )
                ).to_be_visible(timeout=15000)
                page.unroute("**/api/v1/spaces/*/versions/*")
                page.get_by_role("button", name="刷新状态", exact=True).click()
                expect(
                    page.get_by_text(
                        "状态暂时无法更新，将自动重试，也可以手动刷新。", exact=True
                    )
                ).to_have_count(0)
                report["cases"].append(
                    "progress_network_failure_keeps_content_and_recovers"
                )
                docker("start", names["redis"])
                ready(2)
                report["cases"].append(
                    "committed_outbox_survives_real_broker_outage_and_old_current_is_preserved"
                )
                docker("pause", names["index"])
                third = save(documents / "claims-v1.md", "v1")
                stored = (
                    Path(uploads.name)
                    / sid
                    / third["document"]["id"]
                    / third["version"]["id"]
                    / "source.md"
                )
                original = stored.read_bytes()
                stored.write_bytes(b"injected checksum mismatch")
                docker("unpause", names["index"])
                expect(row(3).locator(".badge")).to_have_text("处理失败", timeout=90000)
                expect(row(2).get_by_text("当前检索版本", exact=True)).to_be_visible()
                stored.write_bytes(original)
                page.get_by_role("button", name="重试版本 3 索引", exact=True).click()
                ready(3)
                report["cases"].append(
                    "real_worker_failure_preserves_old_ready_then_retry_activates_same_version"
                )
                if capture:
                    page.screenshot(
                        path=str(pictures / "versions-ready-desktop.png"),
                        full_page=True,
                    )
                    page.set_viewport_size({"width": 390, "height": 844})
                    no_overflow(page)
                    page.screenshot(
                        path=str(pictures / "versions-ready-mobile.png"), full_page=True
                    )
                    page.set_viewport_size({"width": 1440, "height": 1080})
                pdf = save(
                    documents / "incident-runbook-v2.1.pdf", "v2.1", "DemoShop 应急手册"
                )
                ready(1)
                with page.expect_download() as downloaded:
                    page.get_by_role(
                        "button", name="下载版本 1 原文", exact=True
                    ).click()
                assert (
                    Path(downloaded.value.path()).read_bytes()
                    == (documents / "incident-runbook-v2.1.pdf").read_bytes()
                )
                if capture:
                    page.screenshot(
                        path=str(pictures / "pdf-ready-desktop.png"), full_page=True
                    )
                    page.set_viewport_size({"width": 390, "height": 844})
                    no_overflow(page)
                    page.screenshot(
                        path=str(pictures / "pdf-ready-mobile.png"), full_page=True
                    )
                    page.set_viewport_size({"width": 1440, "height": 1080})
                report["cases"].append("pdf_ready_and_exact_authenticated_download")
                viewer = browser.new_context().new_page()
                sign_in(viewer, "browser-viewer", password)
                viewer.goto(markdown_url)
                expect(viewer.get_by_text("当前检索版本", exact=True)).to_be_visible()
                expect(viewer.get_by_text("处理详情", exact=True)).to_have_count(0)
                expect(
                    viewer.get_by_role("button", name="重试处理", exact=True)
                ).to_have_count(0)
                report["cases"].append(
                    "viewer_read_only_progress_without_manager_job_details"
                )
                large = "".join(
                    f"# Recovery section {number}\n\n"
                    + "This is a self-authored recovery fixture. " * 24
                    + "\n\n"
                    for number in range(200)
                ).encode()
                recovery = save(
                    {
                        "name": "recovery.md",
                        "mimeType": "text/markdown",
                        "buffer": large,
                    },
                    "*",
                    "Worker 恢复验证（临时）",
                )
                job_url = BASE + f"/api/v1/spaces/{sid}/jobs/{recovery['job_id']}"
                deadline = time.monotonic() + 30
                while page.request.get(job_url).json()["status"] != "running":
                    if time.monotonic() > deadline:
                        raise RuntimeError("Recovery fixture did not enter running")
                    time.sleep(0.05)
                docker("rm", "-f", names["index"])
                isolated = settings.model_copy(
                    update={"database_url": SecretStr(environment["DATABASE_URL"])}
                )
                with ThreadPoolExecutor(max_workers=1) as pool:
                    recovered = pool.submit(
                        run_async,
                        recover_once(
                            isolated, now=datetime.now(UTC) + timedelta(seconds=90)
                        ),
                    ).result(timeout=30)
                assert recovered == 1
                start_worker()
                ready(1)
                job = page.request.get(job_url).json()
                assert job["dispatch_generation"] == 2 and job["attempts"] == 2
                report["cases"].append(
                    "real_index_worker_container_exit_and_new_generation_recovery"
                )
                report["recovery_scan_clock_advanced_seconds"] = 90
                assert not errors
                report.update(
                    passed=True,
                    javascript_errors=len(errors),
                    real_local_embedding=True,
                )

                async def verify_vectors():
                    engine = create_engine(isolated)
                    try:
                        async with engine.connect() as connection:
                            count = await connection.scalar(
                                text(
                                    "SELECT count(*) FROM chunks WHERE public.vector_dims(embedding)=512"
                                )
                            )
                            pages = (
                                (
                                    await connection.execute(
                                        text(
                                            "SELECT DISTINCT locator->>'page_start' FROM chunks WHERE version_id=:vid"
                                        ),
                                        {"vid": pdf["version"]["id"]},
                                    )
                                )
                                .scalars()
                                .all()
                            )
                            assert set(pages) == {"1", "2"}
                            assert count > 0
                            calls = await connection.scalar(
                                text("SELECT count(*) FROM model_calls")
                            )
                            assert (
                                await connection.scalar(
                                    text(
                                        "SELECT count(*) FROM model_calls WHERE cost_estimate>0"
                                    )
                                )
                                == 0
                            )
                            return {
                                "chunks_512_dimensions": count,
                                "model_call_records": calls,
                                "pdf_physical_pages": [1, 2],
                            }
                    finally:
                        await engine.dispose()

                with ThreadPoolExecutor(max_workers=1) as pool:
                    report["database_evidence"] = pool.submit(
                        run_async, verify_vectors()
                    ).result(timeout=30)
            finally:
                browser.close()
    finally:
        for name in reversed(owned):
            label = docker(
                "inspect",
                "--format",
                '{{index .Config.Labels "devpilot.acceptance"}}',
                name,
                check=False,
            )
            if label == schema:
                log = docker("logs", "--tail", "120", name, check=False)
                (PROJECT_ROOT / "var/logs" / (name + ".log")).write_text(
                    log, encoding="utf-8"
                )
                docker("rm", "-f", name, check=False)
        for process in reversed(processes):
            stop_owned(process)
        for handle in handles:
            handle.close()
        run_async(clear_rate_keys(prefix))
        run_async(schema_action(settings, schema, drop=True))
        uploads.cleanup()
        report.update(
            isolated_uploads_removed=True,
            owned_linux_containers_removed=True,
            isolated_schema_removed=True,
            finished_at=datetime.now(UTC).isoformat(),
        )
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
    print(
        json.dumps(
            {
                "passed": report.get("passed", False),
                "cases": report["cases"],
                "report": str(report_path),
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--report", type=Path, default=PROJECT_ROOT / "docs/acceptance/S05-browser.json"
    )
    parser.add_argument("--no-screenshots", action="store_true")
    parser.add_argument("--docker-exe", required=True)
    parser.add_argument("--container-web", action="store_true")
    arguments = parser.parse_args()
    acceptance(
        arguments.report,
        arguments.docker_exe,
        capture=not arguments.no_screenshots,
        container_web=arguments.container_web,
    )
