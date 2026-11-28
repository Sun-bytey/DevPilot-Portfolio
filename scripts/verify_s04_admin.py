"""Verify a real account through HTTP and retain explicitly labeled S04 demo documents."""

import argparse
import hashlib
import json
import os
from pathlib import Path
from uuid import UUID, uuid4

import httpx
from devpilot.config import PROJECT_ROOT


def verify(base: str, sid: UUID, username: str) -> dict:
    password = os.environ.get("DEVPILOT_TEST_ACCOUNT_PASSWORD")
    if not password:
        raise RuntimeError(
            "Set DEVPILOT_TEST_ACCOUNT_PASSWORD in the current process only"
        )
    records = []
    with httpx.Client(
        base_url=base + "/api/v1", headers={"Origin": base}, timeout=60, trust_env=False
    ) as client:
        login = client.post(
            "/auth/login", json={"username": username, "password": password}
        )
        assert login.status_code == 200, "Existing account login failed"
        client.headers["X-CSRF-Token"] = login.json()["csrf_token"]
        space = client.get(f"/spaces/{sid}")
        assert space.status_code == 200 and space.json()["role"] == "owner"
        response = client.get(f"/spaces/{sid}/documents", params={"limit": 100})
        assert response.status_code == 200
        existing = {item["title"]: item for item in response.json()["items"]}
        for title, filenames, tags in [
            (
                "DemoShop 领取规范（S04 自编样例）",
                ["claims-v2.md", "claims-v2.1.md"],
                ["v2", "v2.1"],
            ),
            (
                "DemoShop 应急手册（S04 自编样例）",
                ["incident-runbook-v2.1.pdf"],
                ["v2.1"],
            ),
        ]:
            did = existing.get(title, {}).get("id")
            for filename, tag in zip(filenames, tags, strict=True):
                path = PROJECT_ROOT / "samples/documents" / filename
                data = path.read_bytes()
                mime = "application/pdf" if path.suffix == ".pdf" else "text/markdown"
                response = client.post(
                    f"/spaces/{sid}/documents" + (f"/{did}/versions" if did else ""),
                    files={"file": (filename, data, mime)},
                    data={"title": title, "applicable_versions": json.dumps([tag])},
                    headers={"Idempotency-Key": str(uuid4())},
                )
                assert response.status_code == 201, response.text
                result = response.json()
                did = result["document"]["id"]
                version = result["version"]
                assert version["index_status"] == "pending" and result["job_id"] is None
                assert result["document"]["current_version_id"] is None
                downloaded = client.get(
                    f"/spaces/{sid}/versions/{version['id']}/source"
                )
                assert downloaded.status_code == 200 and downloaded.content == data
                assert (
                    hashlib.sha256(downloaded.content).hexdigest() == version["sha256"]
                )
                records.append(
                    {
                        "document_id": did,
                        "version_id": version["id"],
                        "version_no": version["version_no"],
                        "filename": filename,
                        "index_status": version["index_status"],
                        "source_matches": True,
                    }
                )
        assert client.post("/auth/logout").status_code == 204
    return {
        "stage": "S04",
        "passed": True,
        "username": username,
        "space_id": str(sid),
        "checks": [
            "existing_account_login_and_owner_scope",
            "two_self_authored_documents_three_pending_versions",
            "http_multipart_and_authenticated_exact_download",
            "pending_has_no_job_or_current_pointer",
            "logout",
        ],
        "retained_samples": records,
        "paid_model_calls": 0,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:5103")
    parser.add_argument("--space-id", type=UUID, required=True)
    parser.add_argument("--username", required=True)
    parser.add_argument("--report", type=Path, required=True)
    arguments = parser.parse_args()
    result = verify(
        arguments.base_url.rstrip("/"), arguments.space_id, arguments.username
    )
    arguments.report.parent.mkdir(parents=True, exist_ok=True)
    arguments.report.write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    print(
        json.dumps(
            {"passed": True, "retained_versions": len(result["retained_samples"])}
        )
    )
