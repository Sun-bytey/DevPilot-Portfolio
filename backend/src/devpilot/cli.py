import argparse
import asyncio
import getpass
import os
import re
import sys
from pathlib import Path
from uuid import uuid4

from alembic import command
from alembic.config import Config
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from devpilot.audit.service import record
from devpilot.auth.models import AuthSession, User
from devpilot.auth.passwords import hash_password
from devpilot.db import create_engine, create_session_factory, load_models
from devpilot.errors import AppError


def migration_config() -> Config:
    return Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))


async def account_command(action: str, username: str, password: str | None) -> None:
    load_models()
    username = username.strip().lower()
    if not re.fullmatch(r"[a-z0-9_.-]{3,64}", username):
        raise ValueError("用户名须为 3–64 位字母、数字或 _ . -。")
    encoded = await asyncio.to_thread(hash_password, password) if password is not None else None
    engine = create_engine()
    factory = create_session_factory(engine)
    try:
        async with factory() as session, session.begin():
            user = await session.scalar(
                select(User).where(User.username == username).with_for_update()
            )
            if action == "create":
                if user is not None:
                    raise AppError("USERNAME_EXISTS", "账号已存在。", status_code=409)
                assert encoded is not None
                user = User(id=uuid4(), username=username, password_hash=encoded)
                session.add(user)
                await session.flush()
            else:
                if user is None:
                    raise AppError("RESOURCE_NOT_FOUND", "账号不存在。", status_code=404)
                if action == "disable":
                    user.is_active = False
                elif action == "reset-password":
                    assert encoded is not None
                    user.password_hash = encoded
                else:
                    raise ValueError("不支持的账号操作。")
                await session.execute(delete(AuthSession).where(AuthSession.user_id == user.id))
            record(
                session,
                actor_id=None,
                space_id=None,
                action=f"account.{action}",
                resource_type="user",
                resource_id=user.id,
                details={"username": username},
            )
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description="DevPilot 本机账号与数据库管理")
    subcommands = parser.add_subparsers(dest="group", required=True)
    accounts = subcommands.add_parser("account").add_subparsers(dest="action", required=True)
    for name in ("create", "disable", "reset-password"):
        account = accounts.add_parser(name)
        account.add_argument("username")
        if name != "disable":
            account.add_argument("--password-env", help="读取并从本进程移除指定密码环境变量")
    database = subcommands.add_parser("db").add_subparsers(dest="action", required=True)
    database.add_parser("upgrade")
    database.add_parser("check")
    cleanup = subcommands.add_parser("cleanup", help="清理到期会话和幂等记录")
    cleanup.set_defaults(action="cleanup")
    runs = subcommands.add_parser("run").add_subparsers(dest="action", required=True)
    recovery = runs.add_parser("recover", help="旧执行者停止后重新检查双锁并恢复同一运行")
    recovery.add_argument("run_id")
    arguments = parser.parse_args()
    try:
        if arguments.group == "db":
            config = migration_config()
            if arguments.action == "upgrade":
                command.upgrade(config, "head")
                from devpilot.agent.checkpoints import initialize_checkpoints
                from devpilot.config import get_settings

                asyncio.run(
                    initialize_checkpoints(get_settings()),
                    loop_factory=asyncio.SelectorEventLoop
                    if sys.platform == "win32"
                    else asyncio.new_event_loop,
                )
            else:
                command.check(config)
        elif arguments.group == "run":
            from uuid import UUID

            from devpilot.config import get_settings
            from devpilot.runs.recovery import recover_runs

            load_models()
            asyncio.run(
                recover_runs(get_settings(), operator_run=UUID(arguments.run_id)),
                loop_factory=asyncio.SelectorEventLoop
                if sys.platform == "win32"
                else asyncio.new_event_loop,
            )
        else:
            password = None
            if arguments.group == "account" and arguments.action != "disable":
                if arguments.password_env:
                    password = os.environ.pop(arguments.password_env, None)
                    if not password:
                        raise ValueError("密码环境变量为空。")
                else:
                    password = getpass.getpass("密码（12–128 字符）：")
                    if password != getpass.getpass("再次输入密码："):
                        raise ValueError("两次密码不一致。")
            coroutine = (
                cleanup_expired()
                if arguments.group == "cleanup"
                else account_command(arguments.action, arguments.username, password)
            )
            asyncio.run(
                coroutine,
                loop_factory=asyncio.SelectorEventLoop
                if sys.platform == "win32"
                else asyncio.new_event_loop,
            )
        print("操作完成。")
    except (AppError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from None
    except IntegrityError:
        print("数据库约束冲突，操作已回滚。", file=sys.stderr)
        raise SystemExit(1) from None


async def cleanup_expired() -> None:
    load_models()
    from datetime import UTC, datetime

    from devpilot.idempotency import IdempotencyRecord

    engine = create_engine()
    factory = create_session_factory(engine)
    try:
        async with factory() as session, session.begin():
            now = datetime.now(UTC)
            await session.execute(delete(AuthSession).where(AuthSession.expires_at <= now))
            await session.execute(
                delete(IdempotencyRecord).where(IdempotencyRecord.expires_at <= now)
            )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    main()
