"""Verify S03 UI against isolated accounts, schema and real API/Vite."""

import argparse
import json
import os
import secrets
import shutil
import subprocess
import sys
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


def acceptance(report_path: Path) -> None:
    for port in (5103, 8103):
        available(port)
    settings = get_settings()
    schema = "s03_browser_" + uuid4().hex
    prefix = "devpilot:s03:browser:" + schema
    password = secrets.token_urlsafe(24)
    environment = os.environ.copy()
    environment.update(
        DATABASE_URL=make_url(settings.database_url.get_secret_value())
        .update_query_dict({"options": f"-csearch_path={schema}"})
        .render_as_string(hide_password=False),
        ALLOWED_ORIGINS=BASE,
        COOKIE_SECURE="false",
        AUTH_RATE_PREFIX=prefix,
        DEVPILOT_BROWSER_PASSWORD=password,
    )
    report: dict = {
        "started_at": datetime.now(UTC).isoformat(),
        "stage": "S03",
        "sample": "isolated self-authored test data",
        "cases": [],
        "paid_model_calls": 0,
    }
    processes: list[subprocess.Popen] = []
    handles = []
    pictures = PROJECT_ROOT / "docs/acceptance/S03-assets"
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
            handle = (PROJECT_ROOT / f"var/logs/s03-browser-{name}.log").open("wb")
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
                context = browser.new_context(viewport={"width": 1440, "height": 1080})
                owner = context.new_page()
                errors: list[str] = []
                owner.on("pageerror", lambda error: errors.append(type(error).__name__))
                sign_in(owner, "browser-owner", password)
                owner.get_by_role("button", name="创建空间", exact=True).click()
                owner.get_by_label("空间名称", exact=True).fill("DemoShop 研发协作")
                owner.get_by_role("button", name="确认创建", exact=True).click()
                expect(
                    owner.get_by_role("heading", name="DemoShop 研发协作", exact=True)
                ).to_be_visible()
                sid = owner.url.split("/s/")[1].split("/")[0]
                owner.get_by_label("已有账号的用户名", exact=True).fill(
                    "browser-viewer"
                )
                owner.get_by_label("空间角色", exact=True).select_option("viewer")
                owner.get_by_role("button", name="添加成员", exact=True).click()
                expect(owner.get_by_role("status")).to_contain_text("成员已添加")
                owner.goto(BASE + f"/s/{sid}/issues")
                expect(
                    owner.get_by_role("heading", name="工单", exact=True)
                ).to_be_visible()
                owner.get_by_role("button", name="新建工单", exact=True).click()
                owner.get_by_label("工单标题", exact=True).fill(
                    "领取接口重复点击产生重复记录"
                )
                owner.get_by_label("问题描述", exact=True).fill(
                    "自建 DemoShop 场景：重复点击领取按钮时产生两条领取记录。"
                )
                owner.get_by_label("复现步骤", exact=True).fill(
                    "进入领取页面\n连续点击两次领取按钮"
                )
                owner.get_by_label("验收条件", exact=True).fill(
                    "同一操作只创建一条记录\n重复请求返回一致结果"
                )
                owner.get_by_label("优先级", exact=True).select_option("high")
                owner.get_by_label("负责人", exact=True).select_option(
                    label="browser-owner"
                )
                owner.screenshot(
                    path=str(pictures / "issue-create-desktop.png"), full_page=True
                )
                owner.set_viewport_size({"width": 390, "height": 844})
                no_overflow(owner)
                owner.screenshot(
                    path=str(pictures / "issue-create-mobile.png"), full_page=True
                )
                owner.set_viewport_size({"width": 1440, "height": 1080})
                owner.get_by_role("button", name="创建工单", exact=True).click()
                expect(
                    owner.get_by_role(
                        "heading",
                        name="DP-000001 · 领取接口重复点击产生重复记录",
                        exact=True,
                    )
                ).to_be_visible()
                issue_url = owner.url
                owner.reload()
                expect(
                    owner.get_by_role("heading", name="问题描述", exact=True)
                ).to_be_visible()
                report["cases"].append("create_issue_and_reload")
                second = context.new_page()
                second.goto(issue_url)
                second.get_by_role("button", name="编辑工单", exact=True).click()
                second.get_by_label("工单标题", exact=True).fill(
                    "窗口乙尚未提交的领取接口编辑"
                )
                owner.get_by_role("button", name="编辑工单", exact=True).click()
                owner.get_by_label("工单标题", exact=True).fill(
                    "窗口甲修复领取接口重复提交"
                )
                owner.get_by_role("button", name="保存工单", exact=True).click()
                expect(owner.get_by_role("status")).to_contain_text("工单已保存")
                second.get_by_role("button", name="保存工单", exact=True).click()
                expect(second.get_by_role("alert")).to_contain_text("工单已被更新")
                expect(second.get_by_label("工单标题", exact=True)).to_have_value(
                    "窗口乙尚未提交的领取接口编辑"
                )
                second.once("dialog", lambda dialog: dialog.accept())
                second.get_by_role(
                    "button", name="重新加载最新工单", exact=True
                ).click()
                expect(
                    second.get_by_role(
                        "heading",
                        name="DP-000001 · 窗口甲修复领取接口重复提交",
                        exact=True,
                    )
                ).to_be_visible()
                second.close()
                report["cases"].append("two_window_conflict_preserves_draft")
                for status in ("in_progress", "resolved", "closed", "open"):
                    owner.get_by_label("目标状态", exact=True).select_option(status)
                    owner.get_by_label("变更原因", exact=False).fill(
                        "回归检查后继续处理。"
                    )
                    owner.get_by_role("button", name="更新状态", exact=True).click()
                    expect(owner.get_by_role("status")).to_contain_text(
                        "工单状态已更新"
                    )
                owner.get_by_label("添加评论", exact=True).fill(
                    "已补充回归步骤，等待复核。"
                )
                owner.get_by_role("button", name="发表评论", exact=True).click()
                expect(owner.get_by_role("status")).to_contain_text("评论已添加")
                owner.get_by_text("修订 1 · 创建工单", exact=False).click()
                expect(
                    owner.get_by_role(
                        "heading", name="领取接口重复点击产生重复记录", exact=True
                    )
                ).to_be_visible()
                report["cases"].append("status_flow_reopen_comment_and_history")
                no_overflow(owner)
                owner.evaluate("window.scrollTo(0, 0)")
                owner.screenshot(
                    path=str(pictures / "issue-detail-desktop.png"), full_page=True
                )
                owner.set_viewport_size({"width": 390, "height": 844})
                no_overflow(owner)
                owner.screenshot(
                    path=str(pictures / "issue-detail-mobile.png"), full_page=True
                )
                owner.get_by_role("link", name="返回工单列表", exact=True).click()
                owner.get_by_label("关键词", exact=True).fill("领取")
                owner.get_by_label("状态", exact=True).select_option("open")
                owner.get_by_label("优先级筛选", exact=True).select_option("high")
                owner.get_by_label("负责人筛选", exact=True).select_option(
                    label="browser-owner"
                )
                owner.get_by_role("button", name="筛选工单", exact=True).click()
                expect(
                    owner.get_by_role(
                        "link", name="DP-000001 窗口甲修复领取接口重复提交", exact=False
                    )
                ).to_be_visible()
                no_overflow(owner)
                owner.screenshot(
                    path=str(pictures / "issue-list-mobile.png"), full_page=True
                )
                owner.set_viewport_size({"width": 1440, "height": 1080})
                owner.screenshot(
                    path=str(pictures / "issue-list-desktop.png"), full_page=True
                )
                report["cases"].append("keyword_status_priority_assignee_filters")
                owner.route("**/api/v1/spaces/*/issues?*", lambda route: route.abort())
                owner.get_by_role("button", name="筛选工单", exact=True).click()
                expect(owner.get_by_role("alert")).to_contain_text("连接中断")
                owner.unroute("**/api/v1/spaces/*/issues?*")
                owner.get_by_role("button", name="重新加载列表", exact=True).click()
                expect(owner.get_by_role("alert")).to_have_count(0)
                report["cases"].append("network_error_retry")
                viewer_context = browser.new_context()
                viewer = viewer_context.new_page()
                sign_in(viewer, "browser-viewer", password)
                viewer.goto(issue_url)
                expect(
                    viewer.get_by_role("heading", name="问题描述", exact=True)
                ).to_be_visible()
                expect(
                    viewer.get_by_role("button", name="编辑工单", exact=True)
                ).to_have_count(0)
                expect(
                    viewer.get_by_role("button", name="发表评论", exact=True)
                ).to_have_count(0)
                outsider_context = browser.new_context()
                outsider = outsider_context.new_page()
                sign_in(outsider, "browser-outsider", password)
                outsider.goto(issue_url)
                expect(
                    outsider.get_by_role("heading", name="无法访问这个工单", exact=True)
                ).to_be_visible()
                report["cases"].append("viewer_read_only_and_cross_space_denial")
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
        report.update(
            isolated_schema_removed=True, finished_at=datetime.now(UTC).isoformat()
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
        "--report", type=Path, default=PROJECT_ROOT / "docs/acceptance/S03-browser.json"
    )
    arguments = parser.parse_args()
    acceptance(arguments.report)
