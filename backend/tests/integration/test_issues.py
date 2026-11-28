import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from backend.tests.identity_support import Harness
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import IntegrityError

from devpilot.audit.models import AuditLog
from devpilot.idempotency import IdempotencyRecord
from devpilot.issues.models import Issue, IssueComment, IssueRevision

pytestmark = pytest.mark.integration
FIELDS = {
    "title": "领取接口重复请求产生重复记录",
    "description": "重复点击领取按钮时，应返回同一领取结果。",
    "reproduction_steps": ["进入活动页面", "连续点击领取按钮"],
    "acceptance_criteria": ["只生成一条领取记录"],
    "priority": "high",
    "assignee_id": None,
}


async def create(client: httpx.AsyncClient, sid: str, **overrides: object) -> dict:
    response = await client.post(
        f"/api/v1/spaces/{sid}/issues",
        json={**FIELDS, **overrides},
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def test_issue_create_edit_comment_and_immutable_history(harness: Harness) -> None:
    owner = await harness.login("owner")
    sid = (await harness.space(owner))["id"]
    issue = await create(owner, sid)
    assert issue["issue_no"] == "DP-000001" and issue["revision"] == 1
    assert issue["metadata"]["origin"] == "manual" and issue["source_approval_id"] is None
    path = f"/api/v1/spaces/{sid}/issues/{issue['id']}"
    response = await owner.patch(
        path, json={**FIELDS, "title": "编辑后的领取接口问题", "expected_revision": 1}
    )
    assert response.status_code == 200 and response.json()["revision"] == 2
    comment = await owner.post(
        path + "/comments",
        json={"body": "已复现，准备修复。"},
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert comment.status_code == 201 and comment.json()["author_username"] == "owner"
    history = (await owner.get(path + "/revisions")).json()["items"]
    assert [item["revision"] for item in history] == [2, 1]
    assert history[1]["snapshot"]["title"] == FIELDS["title"]
    assert (await owner.get(path + "/comments")).json()["items"][0]["body"] == "已复现，准备修复。"
    async with harness.app.state.session_factory() as session:
        stored = await session.get(Issue, UUID(issue["id"]))
        assert stored.title == "编辑后的领取接口问题" and stored.revision == 2
        assert await session.scalar(select(func.count()).select_from(IssueRevision)) == 2
    for table in ("issue_revisions", "issue_comments"):
        for action in (
            f"UPDATE {table} SET {'action' if table == 'issue_revisions' else 'body'} = 'tampered'",
            f"DELETE FROM {table}",
        ):
            with pytest.raises(IntegrityError):
                async with harness.app.state.engine.begin() as connection:
                    await connection.execute(text(action))


async def test_transition_flow_reopen_reason_and_revision(harness: Harness) -> None:
    owner = await harness.login("owner")
    sid = (await harness.space(owner))["id"]
    issue = await create(owner, sid)
    path = f"/api/v1/spaces/{sid}/issues/{issue['id']}/transition"
    revision = 1
    for status in ("in_progress", "resolved", "closed", "open", "in_progress", "resolved", "open"):
        if status == "open":
            rejected = await owner.post(
                path,
                json={"target_status": status, "expected_revision": revision},
                headers={"Idempotency-Key": str(uuid4())},
            )
            assert rejected.status_code == 422
        payload = {
            "target_status": status,
            "expected_revision": revision,
            "reason": "回归测试发现问题仍存在。",
        }
        headers = {"Idempotency-Key": str(uuid4())}
        response = await owner.post(path, json=payload, headers=headers)
        assert response.status_code == 200, response.text
        revision += 1
        assert response.json()["status"] == status and response.json()["revision"] == revision
        assert (await owner.post(path, json=payload, headers=headers)).json() == response.json()
    illegal = await owner.post(
        path,
        json={"target_status": "closed", "expected_revision": revision},
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert illegal.status_code == 409 and illegal.json()["error"]["code"] == "INVALID_TRANSITION"
    stale = await owner.post(
        path,
        json={"target_status": "in_progress", "expected_revision": 1},
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "REVISION_CONFLICT"
    history = (await owner.get(path.removesuffix("/transition") + "/revisions")).json()["items"]
    assert len(history) == revision
    assert history[0]["reason"] == "回归测试发现问题仍存在。"


async def test_role_matrix_assignee_scope_and_membership_revocation(harness: Harness) -> None:
    owner = await harness.login("owner")
    sid = (await harness.space(owner))["id"]
    for name, role in (("member", "member"), ("maintainer", "maintainer"), ("viewer", "viewer")):
        await harness.add(owner, sid, name, role)
    member = await harness.login("member")
    viewer = await harness.login("viewer")
    maintainer = await harness.login("maintainer")
    outsider = await harness.login("outsider")
    issue = await create(owner, sid)
    path = f"/api/v1/spaces/{sid}/issues/{issue['id']}"
    assert (await member.patch(path, json={**FIELDS, "expected_revision": 1})).status_code == 403
    for method, suffix, body in (
        ("POST", "", FIELDS),
        ("PATCH", "/" + issue["id"], {**FIELDS, "expected_revision": 1}),
        ("POST", "/" + issue["id"] + "/comments", {"body": "越权"}),
        (
            "POST",
            "/" + issue["id"] + "/transition",
            {"target_status": "in_progress", "expected_revision": 1},
        ),
    ):
        response = await viewer.request(
            method,
            f"/api/v1/spaces/{sid}/issues" + suffix,
            json=body,
            headers={"Idempotency-Key": str(uuid4())},
        )
        assert response.status_code == 403
    assert (await viewer.get(path)).status_code == 200
    assert (await viewer.get(f"/api/v1/spaces/{sid}/issues/assignees")).status_code == 200
    assert (await outsider.get(path)).status_code == 404
    for assignee in (str(harness.users["outsider"]), str(uuid4())):
        response = await owner.post(
            f"/api/v1/spaces/{sid}/issues",
            json={**FIELDS, "assignee_id": assignee},
            headers={"Idempotency-Key": str(uuid4())},
        )
        assert response.status_code == 400
    assigned = await maintainer.patch(
        path, json={**FIELDS, "assignee_id": str(harness.users["member"]), "expected_revision": 1}
    )
    assert assigned.status_code == 200
    changed = await member.patch(path, json={**FIELDS, "expected_revision": 2})
    assert changed.status_code == 200
    own = await create(member, sid)
    assert own["creator_id"] == str(harness.users["member"])
    assert (
        await member.patch(
            f"/api/v1/spaces/{sid}/issues/{own['id']}", json={**FIELDS, "expected_revision": 1}
        )
    ).status_code == 200
    assert (
        await member.post(
            path + "/comments", json={"body": "协作反馈"}, headers={"Idempotency-Key": str(uuid4())}
        )
    ).status_code == 201
    memberships = (await owner.get(f"/api/v1/spaces/{sid}/members")).json()["items"]
    membership = next(item for item in memberships if item["username"] == "member")
    assert (
        await owner.delete(
            f"/api/v1/spaces/{sid}/members/{harness.users['member']}",
            params={"expected_revision": membership["revision"]},
        )
    ).status_code == 204
    assert (await member.get(path)).status_code == 404
    other_sid = (await harness.space(owner, "另一个空间"))["id"]
    for suffix in ("", "/comments", "/revisions"):
        assert (
            await owner.get(f"/api/v1/spaces/{other_sid}/issues/{issue['id']}" + suffix)
        ).status_code == 404


async def test_concurrent_edits_idempotency_and_unique_numbers(harness: Harness) -> None:
    owner = await harness.login("owner")
    sid = (await harness.space(owner))["id"]
    headers = {"Idempotency-Key": str(uuid4())}

    async def post() -> httpx.Response:
        return await owner.post(f"/api/v1/spaces/{sid}/issues", json=FIELDS, headers=headers)

    first, second = await asyncio.gather(post(), post())
    assert first.status_code == second.status_code == 201 and first.json() == second.json()
    assert (
        await owner.post(
            f"/api/v1/spaces/{sid}/issues",
            json={**FIELDS, "title": "另一份不同的工单内容"},
            headers=headers,
        )
    ).status_code == 409
    path = f"/api/v1/spaces/{sid}/issues/{first.json()['id']}"
    edits = await asyncio.gather(
        *[
            owner.patch(path, json={**FIELDS, "title": title, "expected_revision": 1})
            for title in ("窗口甲提交的工单标题", "窗口乙提交的工单标题")
        ]
    )
    assert sorted(response.status_code for response in edits) == [200, 409]
    assert len((await owner.get(path + "/revisions")).json()["items"]) == 2
    key = {"Idempotency-Key": str(uuid4())}
    a, b = await asyncio.gather(
        *[
            owner.post(path + "/comments", json={"body": "同一评论重试"}, headers=key)
            for _ in range(2)
        ]
    )
    assert a.status_code == b.status_code == 201 and a.json() == b.json()
    assert len((await owner.get(path + "/comments")).json()["items"]) == 1
    issues = await asyncio.gather(*[create(owner, sid) for _ in range(3)])
    assert len({item["issue_no"] for item in [first.json(), *issues]}) == 4


async def test_filters_and_all_paginations(harness: Harness) -> None:
    owner = await harness.login("owner")
    sid = (await harness.space(owner))["id"]
    await harness.add(owner, sid, "member", "member")
    issue = await create(
        owner, sid, title="百分号%和下划线_应按文字搜索", assignee_id=str(harness.users["member"])
    )
    await create(owner, sid, priority="low")
    base = f"/api/v1/spaces/{sid}/issues"
    filtered = await owner.get(
        base,
        params={
            "query": "%",
            "priority": "high",
            "status": "open",
            "assignee_id": str(harness.users["member"]),
        },
    )
    assert [item["id"] for item in filtered.json()["items"]] == [issue["id"]]
    assert (await owner.get(base, params={"query": "' OR 1=1 --"})).json()["items"] == []
    page = (await owner.get(base, params={"limit": 1})).json()
    second = (await owner.get(base, params={"limit": 1, "cursor": page["next_cursor"]})).json()
    assert page["items"][0]["id"] != second["items"][0]["id"] and second["next_cursor"] is None
    assert (await owner.get(base, params={"cursor": "invalid"})).status_code == 400
    path = base + "/" + issue["id"]
    for n in range(3):
        assert (
            await owner.patch(path, json={**FIELDS, "expected_revision": n + 1})
        ).status_code == 200
        assert (
            await owner.post(
                path + "/comments",
                json={"body": f"测试评论 {n}"},
                headers={"Idempotency-Key": str(uuid4())},
            )
        ).status_code == 201
    for suffix in ("/comments", "/revisions"):
        page = (await owner.get(path + suffix, params={"limit": 1})).json()
        second = (
            await owner.get(path + suffix, params={"limit": 1, "cursor": page["next_cursor"]})
        ).json()
        assert page["items"][0] != second["items"][0]
    page = (await owner.get(base + "/assignees", params={"limit": 1})).json()
    second = (
        await owner.get(base + "/assignees", params={"limit": 1, "cursor": page["next_cursor"]})
    ).json()
    assert page["items"][0]["user_id"] != second["items"][0]["user_id"]


async def test_archived_space_blocks_all_issue_writes(harness: Harness) -> None:
    owner = await harness.login("owner")
    sid = (await harness.space(owner))["id"]
    issue = await create(owner, sid)
    comment_headers = {"Idempotency-Key": str(uuid4())}
    comment_path = f"/api/v1/spaces/{sid}/issues/{issue['id']}/comments"
    first_comment = await owner.post(
        comment_path, json={"body": "归档前已完成的评论"}, headers=comment_headers
    )
    assert first_comment.status_code == 201
    response = await owner.post(
        f"/api/v1/spaces/{sid}/archive",
        json={"expected_revision": 1},
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 200
    base = f"/api/v1/spaces/{sid}/issues"
    for method, path, body in (
        ("POST", base, FIELDS),
        ("PATCH", base + "/" + issue["id"], {**FIELDS, "expected_revision": 1}),
        (
            "POST",
            base + "/" + issue["id"] + "/transition",
            {"target_status": "in_progress", "expected_revision": 1},
        ),
        ("POST", base + "/" + issue["id"] + "/comments", {"body": "归档写入"}),
    ):
        response = await owner.request(
            method, path, json=body, headers={"Idempotency-Key": str(uuid4())}
        )
        assert response.status_code == 409 and response.json()["error"]["code"] == "SPACE_ARCHIVED"
    detail = (await owner.get(base + "/" + issue["id"])).json()
    assert not detail["can_edit"] and not detail["can_comment"]
    replay = await owner.post(
        comment_path, json={"body": "归档前已完成的评论"}, headers=comment_headers
    )
    assert replay.status_code == 201 and replay.json() == first_comment.json()
    assert len((await owner.get(comment_path)).json()["items"]) == 1


async def test_transaction_failure_does_not_leave_partial_issue(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = await harness.login("owner")
    sid = (await harness.space(owner))["id"]

    def fail(*args: object, **kwargs: object) -> None:
        raise RuntimeError("injected audit failure")

    monkeypatch.setattr("devpilot.issues.service.record", fail)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=harness.app, raise_app_exceptions=False),
        base_url="http://testserver",
        cookies=owner.cookies,
        headers=owner.headers,
    ) as client:
        response = await client.post(
            f"/api/v1/spaces/{sid}/issues", json=FIELDS, headers={"Idempotency-Key": str(uuid4())}
        )
        assert response.status_code == 500
    async with harness.app.state.session_factory() as session:
        for model in (Issue, IssueRevision, IssueComment):
            assert await session.scalar(select(func.count()).select_from(model)) == 0
        assert (
            await session.scalar(
                select(func.count())
                .select_from(IdempotencyRecord)
                .where(IdempotencyRecord.scope.like("%issue%"))
            )
            == 0
        )

        assert (
            await session.scalar(
                select(func.count()).select_from(AuditLog).where(AuditLog.action.like("issue.%"))
            )
            == 0
        )


async def test_service_rechecks_actor_and_disabled_assignee(harness: Harness) -> None:
    from sqlalchemy import update

    from devpilot.auth.dependencies import ActorContext
    from devpilot.auth.models import User
    from devpilot.errors import AppError
    from devpilot.issues.schemas import IssueCreate
    from devpilot.issues.service import create_issue
    from devpilot.spaces.models import Role

    owner = await harness.login("owner")
    sid = (await harness.space(owner))["id"]
    await harness.add(owner, sid, "viewer", "viewer")
    await harness.add(owner, sid, "member", "member")
    forged = ActorContext(harness.users["viewer"], UUID(sid), Role.OWNER, 1)
    async with harness.app.state.session_factory() as session:
        with pytest.raises(AppError) as denied:
            await create_issue(session, forged, IssueCreate.model_validate(FIELDS), str(uuid4()))
        assert denied.value.status_code == 403
    async with harness.app.state.session_factory() as session, session.begin():
        await session.execute(
            update(User).where(User.id == harness.users["member"]).values(is_active=False)
        )
    response = await owner.post(
        f"/api/v1/spaces/{sid}/issues",
        json={**FIELDS, "assignee_id": str(harness.users["member"])},
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 400
    options = (await owner.get(f"/api/v1/spaces/{sid}/issues/assignees")).json()["items"]
    assert all(item["username"] != "member" for item in options)
    async with harness.app.state.session_factory() as session:
        actor = ActorContext(harness.users["owner"], UUID(sid), Role.OWNER, 1)
        with pytest.raises(AppError) as invalid:
            await create_issue(
                session, actor, IssueCreate.model_validate(FIELDS), str(uuid4()), origin="seed"
            )
        assert invalid.value.code == "INVALID_SEED_KEY"


async def test_failed_edit_and_comment_preserve_existing_issue(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = await harness.login("owner")
    sid = (await harness.space(owner))["id"]
    issue = await create(owner, sid)
    path = f"/api/v1/spaces/{sid}/issues/{issue['id']}"

    def fail(*args: object, **kwargs: object) -> None:
        raise RuntimeError("injected audit failure")

    with monkeypatch.context() as context:
        context.setattr("devpilot.issues.service.record", fail)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=harness.app, raise_app_exceptions=False),
            base_url="http://testserver",
            cookies=owner.cookies,
            headers=owner.headers,
        ) as client:
            assert (
                await client.patch(
                    path, json={**FIELDS, "title": "不应提交的工单编辑", "expected_revision": 1}
                )
            ).status_code == 500
            assert (
                await client.post(
                    path + "/comments",
                    json={"body": "不应提交的评论"},
                    headers={"Idempotency-Key": str(uuid4())},
                )
            ).status_code == 500
    current = (await owner.get(path)).json()
    assert current["title"] == FIELDS["title"] and current["revision"] == 1
    assert len((await owner.get(path + "/revisions")).json()["items"]) == 1
    assert (await owner.get(path + "/comments")).json()["items"] == []


async def test_seed_cli_is_repeatable_after_record_expiry_and_preserves_edits(
    harness: Harness,
) -> None:
    owner = await harness.login("owner")
    sid = (await harness.space(owner))["id"]
    environment = os.environ.copy()
    environment["DATABASE_URL"] = harness.settings.database_url.get_secret_value()
    arguments = [sys.executable, "scripts/seed.py", "--space-id", sid, "--actor-username", "owner"]

    async def seed() -> dict:
        result = await asyncio.to_thread(
            subprocess.run,
            arguments,
            env=environment,
            capture_output=True,
            check=True,
            text=True,
            timeout=30,
        )
        return json.loads(result.stdout)

    first = await seed()
    entries = (await owner.get(f"/api/v1/spaces/{sid}/issues")).json()["items"]
    assert len(entries) == len(first["issues"]) == 3
    path = f"/api/v1/spaces/{sid}/issues/{entries[0]['id']}"
    assert (
        await owner.patch(
            path, json={**FIELDS, "title": "人工修改的样例应当保留", "expected_revision": 1}
        )
    ).status_code == 200
    async with harness.app.state.session_factory() as session, session.begin():
        await session.execute(
            delete(IdempotencyRecord).where(IdempotencyRecord.scope.like("%issue%"))
        )
    second = await seed()
    assert first == second
    assert (await owner.get(path)).json()["title"] == "人工修改的样例应当保留"
    async with harness.app.state.session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Issue)) == 3
        assert await session.scalar(select(func.count()).select_from(IssueRevision)) == 4
        assert all(
            item.details["origin"] == "seed" for item in await session.scalars(select(Issue))
        )


async def test_s03_migration_upgrade_preserves_s02_data_and_number_width(database_settings) -> None:
    from alembic import command
    from alembic.config import Config

    from devpilot.db import create_engine

    config = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
    config.attributes["database_url"] = database_settings.database_url.get_secret_value()
    await asyncio.to_thread(command.upgrade, config, "0002_identity_integrity")
    engine = create_engine(database_settings)
    uid = uuid4()
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "INSERT INTO users (id,username,password_hash) "
                    "VALUES (:id,'preserved','unchanged-test-hash')"
                ),
                {"id": uid},
            )
        await asyncio.to_thread(command.upgrade, config, "head")
        await asyncio.to_thread(command.check, config)
        async with engine.begin() as connection:
            assert (
                await connection.scalar(
                    text("SELECT username FROM users WHERE id=:id"), {"id": uid}
                )
                == "preserved"
            )
            assert await connection.scalar(text("SELECT next_issue_no()")) == "DP-000001"
            await connection.execute(text("SELECT setval('issue_number_seq',999999)"))
            assert await connection.scalar(text("SELECT next_issue_no()")) == "DP-1000000"
        await asyncio.to_thread(command.downgrade, config, "0002_identity_integrity")
        async with engine.connect() as connection:
            assert (
                await connection.scalar(
                    text("SELECT password_hash FROM users WHERE id=:id"), {"id": uid}
                )
                == "unchanged-test-hash"
            )
            assert await connection.scalar(text("SELECT to_regclass('issues')")) is None
    finally:
        await engine.dispose()
