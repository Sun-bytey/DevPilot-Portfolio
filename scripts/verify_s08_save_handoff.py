"""Browser-only approval-save handoff fixture; no business writes or model calls."""

import argparse
import copy
import json
import os
from pathlib import Path

from devpilot.config import PROJECT_ROOT
from playwright.sync_api import expect, sync_playwright
from verify_s02_browser import BASE, no_overflow, sign_in


def verify(username: str, report_path: Path) -> None:
    public = json.loads(
        (PROJECT_ROOT / "docs/acceptance/S07-admin.json").read_text("utf-8")
    )
    original = public["runs"][0]["run"]
    actual = json.loads(
        (PROJECT_ROOT / "docs/acceptance/S08-browser.json").read_text("utf-8")
    )
    fixture = {
        **original,
        "status": "waiting_approval",
        "approval": actual["pending_run"]["approval"],
        "result": actual["pending_run"]["result"],
        "events": [],
        "tool_observations": [],
    }
    fixture["input"] = "审批保存交接验证（浏览器夹具，仅验证页面状态）"
    fixture["approval"]["payload"]["title"] = "浏览器夹具：审批保存交接验证"
    fixture["approval"]["can_decide"] = True
    initial = copy.deepcopy(fixture["approval"])
    saved = {
        **initial,
        "id": "7fe8c530-345d-4982-8f23-333333333333",
        "draft_revision": initial["draft_revision"] + 1,
        "payload_hash": "a" * 64,
        "payload": {**initial["payload"], "title": "浏览器夹具：新修订已保存"},
    }
    reads, decisions = [], []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1440, "height": 1000})
        page = context.new_page()
        sign_in(page, username, os.environ["DEVPILOT_TEST_ACCOUNT_PASSWORD"])

        def snapshot(route):
            reads.append(True)
            if len(reads) == 1:
                route.fulfill(json=fixture)
            else:
                route.fulfill(
                    status=503,
                    json={
                        "error": {
                            "code": "FIXTURE_REFRESH_UNAVAILABLE",
                            "message": "夹具：保存后的后台刷新暂不可用",
                        }
                    },
                )

        def edit(route):
            assert route.request.method == "PATCH"
            assert (
                route.request.post_data_json["expected_revision"]
                == initial["draft_revision"]
            )
            route.fulfill(json=saved)

        def decide(route):
            decisions.append(route.request.post_data_json)
            route.fulfill(
                json={
                    **fixture,
                    "status": "queued",
                    "approval": {**saved, "status": "approved", "can_decide": False},
                }
            )

        page.route("**/api/v1/runs/" + original["id"], snapshot)
        page.route(
            "**/api/v1/runs/" + original["id"] + "/events?*",
            lambda route: route.abort(),
        )
        page.route("**/api/v1/approvals/" + initial["id"], edit)
        page.route("**/api/v1/approvals/" + saved["id"] + "/decision", decide)
        page.goto(
            BASE
            + f"/s/{original['space_id']}/workspace/{original['conversation_id']}?run={original['id']}"
        )
        page.get_by_role("button", name="修改草稿", exact=True).click()
        page.get_by_label("工单标题", exact=True).fill(saved["payload"]["title"])
        page.get_by_role("button", name="保存修改", exact=True).click()
        expect(
            page.get_by_role("heading", name=saved["payload"]["title"], exact=True)
        ).to_be_visible()
        expect(
            page.get_by_text("草稿修订 " + str(saved["draft_revision"]), exact=False)
        ).to_be_visible()
        expect(
            page.get_by_role("alert").filter(has_text="夹具：保存后的后台刷新暂不可用")
        ).to_be_visible()
        assert len(reads) >= 2
        region = page.get_by_role("region", name="工单人工审批", exact=True)
        assets = PROJECT_ROOT / "docs/acceptance/S08-assets"
        region.screenshot(path=str(assets / "save-handoff-desktop-fixture.png"))
        page.set_viewport_size({"width": 390, "height": 844})
        no_overflow(page)
        region.screenshot(path=str(assets / "save-handoff-mobile-fixture.png"))
        page.get_by_role("button", name="批准并创建工单", exact=True).click()
        expect(page.get_by_text("已批准，正在创建", exact=False)).to_be_visible()
        expect(
            page.get_by_role("button", name="批准并创建工单", exact=True)
        ).not_to_be_visible()
        assert decisions == [
            {
                "decision": "approve",
                "expected_revision": saved["draft_revision"],
                "payload_hash": saved["payload_hash"],
            }
        ]
        browser.close()
    report_path.write_text(
        json.dumps(
            {
                "stage": "S08",
                "passed": True,
                "scope": "explicit browser response fixture: saved revision survives failed background refresh",
                "real_model_output": False,
                "business_database_writes": 0,
                "model_calls": 0,
                "initial_approval_id": initial["id"],
                "saved_approval_id": saved["id"],
                "saved_revision": saved["draft_revision"],
                "failed_snapshot_reads": len(reads) - 1,
                "submitted_decisions": decisions,
                "script": "scripts/verify_s08_save_handoff.py",
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(
        "Saved approval revision survives snapshot failure; only fixture decision sent"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--username", required=True)
    parser.add_argument(
        "--report",
        type=Path,
        default=PROJECT_ROOT / "docs/acceptance/S08-save-handoff.json",
    )
    args = parser.parse_args()
    verify(args.username, args.report)
