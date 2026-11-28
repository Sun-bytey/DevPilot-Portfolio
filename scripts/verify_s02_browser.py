"""Run the S02 browser acceptance against an isolated schema and real API/Vite."""

import argparse
import asyncio
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import httpx
from alembic import command
from alembic.config import Config
from devpilot.config import PROJECT_ROOT, Settings, get_settings
from devpilot.db import create_engine
from playwright.sync_api import BrowserContext, Page, expect, sync_playwright
from playwright.sync_api import Error as PlaywrightError
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

BASE = "http://127.0.0.1:5103"


def run_async(coroutine: object) -> object:
    return asyncio.run(
        coroutine,
        loop_factory=asyncio.SelectorEventLoop
        if sys.platform == "win32"
        else asyncio.new_event_loop,
    )  # type: ignore[arg-type]


async def schema_action(settings: Settings, schema: str, *, drop: bool = False) -> None:
    assert (
        schema.startswith(
            (
                "s02_browser_",
                "s03_browser_",
                "s04_browser_",
                "s05_browser_",
                "s06_browser_",
                "s07_browser_",
                "s08_browser_",
                "s09_browser_",
            )
        )
        and len(schema) == 44
    )
    engine = create_engine(settings)
    try:
        async with engine.begin() as connection:
            sql = (
                f'DROP SCHEMA "{schema}" CASCADE'
                if drop
                else f'CREATE SCHEMA "{schema}"'
            )
            await connection.execute(text(sql))
    finally:
        await engine.dispose()


def available(port: int) -> None:
    with socket.socket() as connection:
        connection.bind(("127.0.0.1", port))


def wait_ready(url: str, process: subprocess.Popen[bytes], timeout: int = 45) -> None:
    deadline = time.monotonic() + timeout
    with httpx.Client(timeout=2, trust_env=False) as client:
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError(
                    "Verification server exited; inspect var/logs/s02-browser-*.log"
                )
            try:
                if client.get(url).status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.25)
    raise RuntimeError("Verification server readiness timeout")


def stop_owned(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return
    if sys.platform == "win32":
        # The Windows venv launcher may delegate to a child; kill only this live owned tree.
        subprocess.run(
            ["taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
            check=False,
            capture_output=True,
            timeout=15,
        )
    else:
        process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def sign_in(page: Page, username: str, password: str) -> None:
    page.goto(BASE + "/login")
    expect(page.get_by_role("heading", name="登录工作空间")).to_be_visible()
    page.get_by_label("用户名", exact=True).fill(username)
    page.get_by_label("密码", exact=True).fill(password)
    page.get_by_role("button", name="登录", exact=True).click()
    expect(page.get_by_role("heading", name="我的空间", exact=True)).to_be_visible()


def no_overflow(page: Page) -> None:
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), (
        "Page overflow"
    )


def acceptance(
    restart_database: bool, docker_exe: str | None, report_path: Path | None = None
) -> bool:
    available(8103)
    available(5103)
    root = PROJECT_ROOT
    settings = get_settings()
    schema = "s02_browser_" + uuid4().hex
    password = secrets.token_urlsafe(24)
    run_async(schema_action(settings, schema))
    url = (
        make_url(settings.database_url.get_secret_value())
        .update_query_dict({"options": f"-csearch_path={schema}"})
        .render_as_string(hide_password=False)
    )
    environment = os.environ.copy()
    environment.update(
        DATABASE_URL=url,
        ALLOWED_ORIGINS=BASE,
        COOKIE_SECURE="false",
        AUTH_RATE_PREFIX=f"devpilot:s02:browser:{schema}",
        DEVPILOT_BROWSER_PASSWORD=password,
    )
    config = Config(str(root / "backend/alembic.ini"))
    config.attributes["database_url"] = url
    logs = root / "var/logs"
    logs.mkdir(parents=True, exist_ok=True)
    pictures = root / "docs/acceptance/S02-assets"
    pictures.mkdir(parents=True, exist_ok=True)
    processes: list[subprocess.Popen[bytes]] = []
    handles = []
    report: dict = {
        "started_at": datetime.now(UTC).isoformat(),
        "cases": [],
        "sample": "isolated generated acceptance accounts and space",
        "paid_model_calls": 0,
    }
    step = "migrate_and_seed"
    try:
        command.upgrade(config, "head")
        for username in (
            "browser-owner",
            "browser-viewer",
            "browser-maintainer",
            "browser-outsider",
        ):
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
                capture_output=True,
                check=False,
                timeout=30,
            )
            if result.returncode:
                raise RuntimeError("Browser acceptance account CLI failed")
        environment.pop("DEVPILOT_BROWSER_PASSWORD")
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        for filename, arguments, directory in (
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
                root,
            ),
            (
                "web",
                [
                    shutil.which("node") or "node",
                    str(root / "frontend/node_modules/vite/bin/vite.js"),
                    "--host",
                    "127.0.0.1",
                    "--port",
                    "5103",
                    "--strictPort",
                ],
                root / "frontend",
            ),
        ):
            handle = (logs / f"s02-browser-{filename}.log").open("wb")
            handles.append(handle)
            processes.append(
                subprocess.Popen(
                    arguments,
                    cwd=directory,
                    env=environment,
                    stdout=handle,
                    stderr=subprocess.STDOUT,
                    creationflags=flags,
                )
            )
        wait_ready("http://127.0.0.1:8103/api/v1/health/ready", processes[0])
        wait_ready(BASE, processes[1])
        step = "browser_flow"
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            contexts: list[BrowserContext] = []
            errors: list[str] = []
            try:
                owner_context = browser.new_context(
                    viewport={"width": 1440, "height": 1080}
                )
                contexts.append(owner_context)
                owner = owner_context.new_page()
                owner.on("pageerror", lambda error: errors.append(str(error)))
                owner.goto(BASE + "/spaces")
                expect(owner).to_have_url(__import__("re").compile(r"/login"))
                owner.screenshot(
                    path=str(pictures / "login-desktop.png"), full_page=True
                )
                owner.get_by_label("用户名", exact=True).fill("browser-owner")
                owner.get_by_label("密码", exact=True).fill("wrong-password")
                owner.get_by_role("button", name="登录", exact=True).click()
                expect(owner.get_by_role("alert")).to_contain_text("用户名或密码不正确")
                sign_in(owner, "browser-owner", password)
                report["cases"].append("route_guard_and_invalid_login")
                expect(owner.get_by_text("还没有可访问的空间")).to_be_visible()
                owner.get_by_role("button", name="创建空间", exact=True).click()
                owner.get_by_label("空间名称", exact=True).fill("S02 浏览器验收空间")
                owner.get_by_role("button", name="确认创建", exact=True).click()
                expect(
                    owner.get_by_role("heading", name="S02 浏览器验收空间", exact=True)
                ).to_be_visible()
                sid = owner.url.split("/s/")[1].split("/")[0]
                owner.reload()
                expect(owner.get_by_label("空间名称", exact=True)).to_have_value(
                    "S02 浏览器验收空间"
                )
                report["cases"].append("create_space_and_reload")
                if restart_database:
                    if not docker_exe:
                        raise ValueError(
                            "Explicit Docker executable required for database restart"
                        )
                    subprocess.run(
                        [
                            docker_exe,
                            "--context",
                            "desktop-linux",
                            "compose",
                            "--project-name",
                            "devpilot",
                            "--project-directory",
                            str(root),
                            "--file",
                            str(root / "compose.yaml"),
                            "restart",
                            "postgres",
                        ],
                        check=True,
                        capture_output=True,
                        timeout=60,
                    )
                    wait_ready(
                        "http://127.0.0.1:8103/api/v1/health/ready", processes[0]
                    )
                    owner.reload()
                    expect(
                        owner.get_by_role(
                            "heading", name="S02 浏览器验收空间", exact=True
                        )
                    ).to_be_visible()
                    report["cases"].append(
                        "postgres_restart_preserves_space_and_session"
                    )
                for username, role in (
                    ("browser-viewer", "viewer"),
                    ("browser-maintainer", "maintainer"),
                ):
                    owner.get_by_label("已有账号的用户名", exact=True).fill(username)
                    owner.get_by_label("空间角色", exact=True).select_option(role)
                    owner.get_by_role("button", name="添加成员", exact=True).click()
                    expect(owner.get_by_role("status")).to_contain_text("成员已添加")
                    expect(
                        owner.get_by_role("row").filter(has_text=username)
                    ).to_be_visible()
                owner.screenshot(
                    path=str(pictures / "settings-desktop.png"), full_page=True
                )
                no_overflow(owner)
                owner.set_viewport_size({"width": 390, "height": 844})
                owner.screenshot(
                    path=str(pictures / "settings-mobile.png"), full_page=True
                )
                no_overflow(owner)
                owner.get_by_role("button", name="空间导航", exact=True).click()
                expect(owner.get_by_role("navigation", name="空间导航")).to_be_visible()
                owner.set_viewport_size({"width": 1440, "height": 1080})
                viewer_context = browser.new_context()
                contexts.append(viewer_context)
                viewer = viewer_context.new_page()
                sign_in(viewer, "browser-viewer", password)
                viewer.goto(BASE + f"/s/{sid}/settings")
                expect(viewer.get_by_label("空间名称", exact=True)).to_be_disabled()
                expect(viewer.get_by_role("heading", name="团队成员")).to_have_count(0)
                me = viewer_context.request.get(BASE + "/api/v1/auth/me").json()
                denial = viewer_context.request.patch(
                    BASE + f"/api/v1/spaces/{sid}",
                    headers={"Origin": BASE, "X-CSRF-Token": me["csrf_token"]},
                    data={"name": "forbidden", "expected_revision": 3},
                )
                assert denial.status == 403
                owner.once("dialog", lambda dialog: dialog.accept())
                owner.get_by_role(
                    "button", name="移除 browser-viewer", exact=True
                ).click()
                expect(owner.get_by_role("status")).to_contain_text("成员已移除")
                viewer.reload()
                expect(
                    viewer.get_by_role("heading", name="无法访问这个空间")
                ).to_be_visible()
                report["cases"].append("viewer_denial_and_membership_revocation")
                outsider_context = browser.new_context()
                contexts.append(outsider_context)
                outsider = outsider_context.new_page()
                sign_in(outsider, "browser-outsider", password)
                outsider.goto(BASE + f"/s/{sid}/settings")
                expect(
                    outsider.get_by_role("heading", name="无法访问这个空间")
                ).to_be_visible()
                report["cases"].append("cross_space_access_denied")
                owner.get_by_label("将所有权转移给", exact=True).select_option(
                    label="browser-maintainer"
                )
                owner.once("dialog", lambda dialog: dialog.accept())
                owner.get_by_role("button", name="转移所有权", exact=True).click()
                expect(owner.get_by_role("status")).to_contain_text("空间所有权已转移")
                expect(
                    owner.get_by_role("button", name="归档空间", exact=True)
                ).to_have_count(0)
                manager_context = browser.new_context()
                contexts.append(manager_context)
                manager = manager_context.new_page()
                sign_in(manager, "browser-maintainer", password)
                manager.goto(BASE + f"/s/{sid}/settings")
                manager.once("dialog", lambda dialog: dialog.accept())
                manager.get_by_role("button", name="归档空间", exact=True).click()
                expect(
                    manager.get_by_text("这个空间已归档，所有设置均为只读。")
                ).to_be_visible()
                expect(manager.get_by_label("空间名称", exact=True)).to_be_disabled()
                report["cases"].append("owner_transfer_and_archive_read_only")
                manager.get_by_role("link", name="返回空间总览").click()
                expect(
                    manager.get_by_role("heading", name="我的空间", exact=True)
                ).to_be_visible()
                manager.screenshot(
                    path=str(pictures / "spaces-desktop.png"), full_page=True
                )
                manager.set_viewport_size({"width": 390, "height": 844})
                manager.screenshot(
                    path=str(pictures / "spaces-mobile.png"), full_page=True
                )
                no_overflow(manager)
                manager.set_viewport_size({"width": 1440, "height": 1080})
                manager.route("**/api/v1/spaces", lambda route: route.abort())
                manager.get_by_role("button", name="刷新列表", exact=True).click()
                expect(manager.get_by_role("alert")).to_contain_text(
                    "连接中断或请求超时"
                )
                manager.unroute("**/api/v1/spaces")
                manager.get_by_role("button", name="重新加载", exact=True).click()
                expect(manager.get_by_role("alert")).to_have_count(0)
                report["cases"].append("network_error_and_retry")
                assert manager.evaluate("Object.keys(localStorage).length") == 0
                manager.get_by_role("button", name="退出登录", exact=True).click()
                expect(
                    manager.get_by_role("heading", name="登录工作空间")
                ).to_be_visible()
                assert (
                    manager_context.request.get(BASE + "/api/v1/spaces").status == 401
                )
                report["cases"].append("logout_revokes_api_and_no_localstorage_tokens")
                assert not errors, "Unexpected browser JavaScript error"
                report["javascript_errors"] = 0
                report["passed"] = True
            finally:
                for context in contexts:
                    context.close()
                browser.close()
    except (
        AssertionError,
        RuntimeError,
        ValueError,
        OSError,
        PlaywrightError,
        subprocess.SubprocessError,
        SQLAlchemyError,
        httpx.HTTPError,
    ) as exc:
        report.update(
            passed=False,
            failed_step=step,
            error_type=type(exc).__name__,
            error=str(exc).replace(password, "[REDACTED]"),
        )
    finally:
        for process in reversed(processes):
            stop_owned(process)
        for handle in handles:
            handle.close()
        cleanup_settings = settings.model_copy()
        redis_code = """import asyncio, os
from redis.asyncio import Redis
from devpilot.config import get_settings
async def clean():
    client=Redis.from_url(get_settings().redis_url.get_secret_value())
    try:
        keys=[key async for key in client.scan_iter(match=os.environ['AUTH_RATE_PREFIX']+':*')]
        if keys: await client.delete(*keys)
    finally: await client.aclose()
asyncio.run(clean())
"""
        subprocess.run(
            [sys.executable, "-c", redis_code], env=environment, check=True, timeout=15
        )
        run_async(schema_action(cleanup_settings, schema, drop=True))
        report["isolated_schema_removed"] = True
        report["finished_at"] = datetime.now(UTC).isoformat()
        destination = report_path or root / "docs/acceptance/S02-browser.json"
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
    print(
        json.dumps(
            {
                "passed": report.get("passed", False),
                "cases": report["cases"],
                "report": str(destination),
            },
            ensure_ascii=False,
        )
    )
    return bool(report.get("passed"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--restart-database", action="store_true")
    parser.add_argument("--docker-exe")
    parser.add_argument("--report", type=Path)
    arguments = parser.parse_args()
    raise SystemExit(
        0
        if acceptance(
            arguments.restart_database, arguments.docker_exe, arguments.report
        )
        else 1
    )
