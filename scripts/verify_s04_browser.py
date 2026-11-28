"""Verify S04 UI against isolated accounts, schema and real API/Vite."""

import argparse
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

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


async def clear_rate_keys(prefix: str) -> None:
    client = Redis.from_url(get_settings().redis_url.get_secret_value())
    try:
        keys = [key async for key in client.scan_iter(match=prefix + ":*")]
        if keys:
            await client.delete(*keys)
    finally:
        await client.aclose()


def acceptance(report_path: Path, *, capture: bool = True) -> None:
    for port in (5103, 8103):
        available(port)
    settings = get_settings()
    schema = "s04_browser_" + uuid4().hex
    prefix = "devpilot:s04:browser:" + schema
    uploads = tempfile.TemporaryDirectory(prefix="devpilot-s04-browser-")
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
    report: dict = {
        "started_at": datetime.now(UTC).isoformat(),
        "stage": "S04",
        "sample": "isolated self-authored test data",
        "cases": [],
        "paid_model_calls": 0,
    }
    processes: list[subprocess.Popen] = []
    handles = []
    pictures = PROJECT_ROOT / "docs/acceptance/S04-assets"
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
            handle = (PROJECT_ROOT / f"var/logs/s04-browser-{name}.log").open("wb")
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
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                context = browser.new_context(
                    viewport={"width": 1440, "height": 1080}, accept_downloads=True
                )
                owner = context.new_page()
                errors: list[str] = []
                owner.on("pageerror", lambda error: errors.append(type(error).__name__))
                sign_in(owner, "browser-owner", password)
                owner.get_by_role("button", name="创建空间", exact=True).click()
                owner.get_by_label("空间名称", exact=True).fill("DemoShop 研发资料")
                owner.get_by_role("button", name="确认创建", exact=True).click()
                expect(
                    owner.get_by_role("heading", name="DemoShop 研发资料", exact=True)
                ).to_be_visible()
                sid = owner.url.split("/s/")[1].split("/")[0]
                owner.get_by_label("已有账号的用户名", exact=True).fill(
                    "browser-viewer"
                )
                owner.get_by_label("空间角色", exact=True).select_option("viewer")
                owner.get_by_role("button", name="添加成员", exact=True).click()
                expect(owner.get_by_role("status")).to_contain_text("成员已添加")
                owner.goto(BASE + f"/s/{sid}/knowledge")
                expect(
                    owner.get_by_text(
                        "还没有资料，上传一份规范或排障手册开始积累。", exact=True
                    )
                ).to_be_visible()
                owner.get_by_role("button", name="上传资料", exact=True).click()
                owner.get_by_label("资料标题", exact=True).fill("DemoShop 领取接口规范")
                sample = PROJECT_ROOT / "samples/documents/claims-v2.1.md"
                owner.get_by_label("原文文件", exact=True).set_input_files(sample)
                owner.get_by_label("适用业务版本", exact=True).fill("v2.1")
                no_overflow(owner)
                capture and owner.screenshot(
                    path=str(pictures / "document-upload-desktop.png"), full_page=True
                )
                owner.set_viewport_size({"width": 390, "height": 844})
                no_overflow(owner)
                capture and owner.screenshot(
                    path=str(pictures / "document-upload-mobile.png"), full_page=True
                )
                owner.set_viewport_size({"width": 1440, "height": 1080})
                owner.get_by_role("button", name="保存原文", exact=True).click()
                expect(
                    owner.get_by_role(
                        "heading", name="DemoShop 领取接口规范", exact=True
                    )
                ).to_be_visible()
                expect(
                    owner.get_by_text("原文已保存，尚无可检索版本。", exact=True)
                ).to_be_visible()
                document_url = owner.url
                owner.reload()
                expect(
                    owner.get_by_role("heading", name="版本记录", exact=True)
                ).to_be_visible()
                with owner.expect_download() as downloaded:
                    owner.get_by_role(
                        "button", name="下载版本 1 原文", exact=True
                    ).click()
                assert Path(downloaded.value.path()).read_bytes() == sample.read_bytes()
                report["cases"].append(
                    "upload_markdown_reload_and_exact_source_download"
                )
                owner.get_by_role("button", name="上传新版本", exact=True).click()
                owner.get_by_label("原文文件", exact=True).set_input_files(sample)
                owner.get_by_label("适用业务版本", exact=True).fill("v2.1")
                owner.get_by_role("button", name="保存原文", exact=True).click()
                expect(owner.locator(".notice[role=status]")).to_contain_text(
                    "已复用历史版本 1"
                )
                assert (
                    owner.get_by_role(
                        "button", name="下载版本 1 原文", exact=True
                    ).count()
                    == 1
                )
                owner.get_by_role("button", name="上传新版本", exact=True).click()
                owner.get_by_label("原文文件", exact=True).set_input_files(
                    PROJECT_ROOT / "samples/documents/claims-v2.md"
                )
                owner.get_by_label("适用业务版本", exact=True).fill("v2")
                owner.get_by_role("button", name="保存原文", exact=True).click()
                expect(
                    owner.get_by_role("button", name="下载版本 2 原文", exact=True)
                ).to_be_visible()
                report["cases"].append("same_content_reuse_and_new_immutable_version")
                owner.get_by_role("button", name="上传资料", exact=True).click()
                owner.get_by_label("资料标题", exact=True).fill("DemoShop 应急手册")
                pdf = PROJECT_ROOT / "samples/documents/incident-runbook-v2.1.pdf"
                owner.get_by_label("原文文件", exact=True).set_input_files(pdf)
                owner.get_by_label("适用业务版本", exact=True).fill("v2.1")
                owner.get_by_role("button", name="保存原文", exact=True).click()
                expect(
                    owner.get_by_role("heading", name="DemoShop 应急手册", exact=True)
                ).to_be_visible()
                with owner.expect_download() as downloaded:
                    owner.get_by_role(
                        "button", name="下载版本 1 原文", exact=True
                    ).click()
                assert Path(downloaded.value.path()).read_bytes() == pdf.read_bytes()
                owner.get_by_text("原文校验信息", exact=True).click()
                no_overflow(owner)
                capture and owner.screenshot(
                    path=str(pictures / "document-detail-desktop.png"), full_page=True
                )
                owner.set_viewport_size({"width": 390, "height": 844})
                no_overflow(owner)
                capture and owner.screenshot(
                    path=str(pictures / "document-detail-mobile.png"), full_page=True
                )
                owner.set_viewport_size({"width": 1440, "height": 1080})
                report["cases"].append(
                    "upload_pdf_and_exact_download_responsive_detail"
                )
                owner.set_viewport_size({"width": 390, "height": 844})
                owner.get_by_role(
                    "link", name="DemoShop 领取接口规范", exact=True
                ).click()
                expect(
                    owner.get_by_role(
                        "heading", name="DemoShop 领取接口规范", exact=True
                    )
                ).to_be_focused()
                owner.get_by_role("button", name="返回资料目录", exact=True).click()
                expect(
                    owner.get_by_role("heading", name="资料目录", exact=True)
                ).to_be_focused()
                owner.get_by_role("link", name="DemoShop 应急手册", exact=True).click()
                expect(
                    owner.get_by_role("heading", name="DemoShop 应急手册", exact=True)
                ).to_be_focused()
                owner.set_viewport_size({"width": 1440, "height": 1080})
                report["cases"].append("mobile_selection_focus_and_return_to_directory")
                viewer = browser.new_context().new_page()
                sign_in(viewer, "browser-viewer", password)
                viewer.goto(document_url)
                expect(
                    viewer.get_by_role("heading", name="版本记录", exact=True)
                ).to_be_visible()
                for label in ("上传资料", "上传新版本", "删除资料"):
                    expect(
                        viewer.get_by_role("button", name=label, exact=True)
                    ).to_have_count(0)
                expect(
                    viewer.get_by_role("button", name="下载版本 1 原文", exact=True)
                ).to_be_visible()
                outsider = browser.new_context().new_page()
                sign_in(outsider, "browser-outsider", password)
                outsider.goto(document_url)
                expect(outsider.get_by_role("alert")).to_be_visible()
                expect(
                    outsider.get_by_role("heading", name="版本记录", exact=True)
                ).to_have_count(0)
                report["cases"].append("read_only_viewer_and_cross_space_denial")
                owner.route(
                    "**/api/v1/spaces/*/documents",
                    lambda route: (
                        route.abort()
                        if route.request.method == "GET"
                        else route.continue_()
                    ),
                )
                owner.reload()
                expect(owner.get_by_role("alert")).to_contain_text("连接中断")
                owner.unroute("**/api/v1/spaces/*/documents")
                owner.get_by_role("button", name="重新加载资料", exact=True).click()
                expect(
                    owner.get_by_role("heading", name="DemoShop 应急手册", exact=True)
                ).to_be_visible()
                expect(owner.get_by_role("alert")).to_have_count(0)
                report["cases"].append("network_error_and_recovery")
                owner.get_by_role("button", name="删除资料", exact=True).click()
                expect(
                    owner.get_by_role("group", name="删除资料确认", exact=True)
                ).to_be_visible()
                owner.get_by_role("button", name="保留资料", exact=True).click()
                owner.get_by_role("button", name="删除资料", exact=True).click()
                owner.get_by_role("button", name="确认删除资料", exact=True).click()
                expect(owner.locator(".notice[role=status]")).to_contain_text(
                    "资料已删除"
                )
                expect(
                    owner.get_by_role("link", name="DemoShop 应急手册", exact=True)
                ).to_have_count(0)
                report["cases"].append("delete_cancel_confirm_and_list_refresh")
                assert not errors
                report.update(passed=True, javascript_errors=len(errors))
            finally:
                browser.close()
    finally:
        for process in reversed(processes):
            stop_owned(process)
        for handle in handles:
            handle.close()
        run_async(clear_rate_keys(prefix))
        run_async(schema_action(settings, schema, drop=True))
        uploads.cleanup()
        report.update(
            isolated_uploads_removed=True,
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
        "--report", type=Path, default=PROJECT_ROOT / "docs/acceptance/S04-browser.json"
    )
    parser.add_argument("--no-screenshots", action="store_true")
    arguments = parser.parse_args()
    acceptance(arguments.report, capture=not arguments.no_screenshots)
