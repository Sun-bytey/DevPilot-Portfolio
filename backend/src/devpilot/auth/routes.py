import asyncio

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy import delete

from devpilot.audit.service import record
from devpilot.auth.dependencies import CurrentDep, SessionDep, check_origin
from devpilot.auth.models import AuthSession
from devpilot.auth.schemas import LoginInput, LoginResponse, UserSummary
from devpilot.auth.service import login
from devpilot.auth.sessions import COOKIE_NAME, find_session, require_csrf
from devpilot.spaces.schemas import SpaceSummary
from devpilot.spaces.service import list_spaces

router = APIRouter(prefix="/auth", tags=["auth"])


class MeResponse(LoginResponse):
    spaces: list[SpaceSummary]


@router.post("/login", response_model=LoginResponse, dependencies=[Depends(check_origin)])
async def login_route(
    data: LoginInput, request: Request, response: Response, session: SessionDep
) -> LoginResponse:
    slots: asyncio.Semaphore = request.app.state.auth_hash_slots
    settings = request.app.state.settings
    result, raw = await login(
        session,
        request.app.state.redis,
        settings,
        data,
        request.client.host if request.client else "unknown",
        slots,
        request.cookies.get(COOKIE_NAME),
    )
    response.set_cookie(
        COOKIE_NAME,
        raw,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
        max_age=settings.session_ttl_seconds,
        path="/api/v1",
    )
    response.headers["Cache-Control"] = "no-store"
    return result


@router.get("/me", response_model=MeResponse)
async def me(current: CurrentDep, session: SessionDep, response: Response) -> MeResponse:
    spaces = await list_spaces(session, current.user_id, limit=20, cursor=None)
    response.headers["Cache-Control"] = "no-store"
    return MeResponse(
        user=UserSummary(id=current.user_id, username=current.username),
        csrf_token=current.csrf_token,
        spaces=spaces.items,
    )


@router.post("/logout", status_code=204, dependencies=[Depends(check_origin)])
async def logout(request: Request, response: Response, session: SessionDep) -> None:
    async with session.begin():
        current = await find_session(session, request.cookies.get(COOKIE_NAME))
        if current:
            require_csrf(current, request.headers.get("x-csrf-token"))
            await session.execute(
                delete(AuthSession).where(AuthSession.token_hash == current.token_hash)
            )
            record(
                session,
                actor_id=current.user_id,
                space_id=None,
                action="auth.logout",
                resource_type="user",
                resource_id=current.user_id,
            )
    response.delete_cookie(
        COOKIE_NAME,
        path="/api/v1",
        httponly=True,
        samesite="lax",
        secure=request.app.state.settings.cookie_secure,
    )
    response.headers["Cache-Control"] = "no-store"
