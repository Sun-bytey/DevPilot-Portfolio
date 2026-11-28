"""Deterministic browser-only newline fixture; no database writes or model calls."""

import argparse
import json
import os
from pathlib import Path

from devpilot.config import PROJECT_ROOT
from playwright.sync_api import expect, sync_playwright
from verify_s02_browser import BASE, sign_in


def verify(username: str, report_path: Path) -> None:
    public = json.loads(
        (PROJECT_ROOT / "docs/acceptance/S07-admin.json").read_text("utf-8")
    )
    run = public["runs"][0]["run"]
    text = "第一行：核对幂等键。\n第二行：重复请求应返回原回执。"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1440, "height": 1000})
        page = context.new_page()
        sign_in(page, username, os.environ["DEVPILOT_TEST_ACCOUNT_PASSWORD"])

        def fixture(route):
            response = route.fetch()
            body = response.json()
            body["result"]["issue_draft"]["description"] = text
            body["result"]["issue_draft"]["title"] = "换行显示测试候选（确定性夹具）"
            route.fulfill(response=response, json=body)

        page.route("**/api/v1/runs/" + run["id"], fixture)
        page.goto(
            BASE
            + f"/s/{run['space_id']}/workspace/{run['conversation_id']}?run={run['id']}"
        )
        heading = page.get_by_role(
            "heading", name="换行显示测试候选（确定性夹具）", exact=True
        )
        expect(heading).to_be_visible()
        heading.evaluate("node => node.scrollIntoView({block: 'start'})")
        description = page.locator(".answer-section .question-text")
        assert description.text_content() == text
        geometry = description.evaluate("""node => {
            const text = node.firstChild, split = text.textContent.indexOf('\\n');
            const first = document.createRange(), second = document.createRange();
            first.setStart(text, 0); first.setEnd(text, split);
            second.setStart(text, split + 1); second.setEnd(text, text.length);
            return {first: first.getBoundingClientRect().toJSON(),
                    second: second.getBoundingClientRect().toJSON(),
                    whiteSpace: getComputedStyle(node).whiteSpace};
        }""")
        assert geometry["whiteSpace"] == "pre-wrap"
        assert geometry["second"]["top"] >= geometry["first"]["bottom"] - 0.5
        assert abs(geometry["first"]["left"] - geometry["second"]["left"]) < 0.5
        screenshot = PROJECT_ROOT / "docs/acceptance/S07-assets/linebreak-fixture.png"
        page.screenshot(path=str(screenshot), full_page=False)
        browser.close()
    report_path.write_text(
        json.dumps(
            {
                "stage": "S07",
                "passed": True,
                "scope": "deterministic browser response fixture for newline rendering only",
                "real_model_output": False,
                "model_calls": 0,
                "database_writes": 0,
                "original_run_id": run["id"],
                "input": text,
                "dom_text": text,
                "geometry": geometry,
                "screenshot": str(screenshot.relative_to(PROJECT_ROOT)),
                "script": "scripts/verify_s07_linebreak.py",
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(
        "Explicit newline rendered on two separate lines; database and model untouched"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--username", required=True)
    parser.add_argument(
        "--report",
        type=Path,
        default=PROJECT_ROOT / "docs/acceptance/S07-linebreak.json",
    )
    args = parser.parse_args()
    verify(args.username, args.report)
