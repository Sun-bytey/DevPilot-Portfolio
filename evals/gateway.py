"""Explicit development-only gateway with a persistent, bounded paid-call ledger."""

import argparse
import asyncio
import hmac
import json
import os
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import httpx
from devpilot.config import get_settings
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from evals.protocol import V2_RETEST_BATCHES

PRICE_SOURCE = "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/"
INPUT_PRICE, OUTPUT_PRICE = 2, 8
R1_RETEST_STAGE = "S11C-R1-retest"
R2_RETEST_STAGE = "S11C-R2-retest"
R3_RETEST_STAGE = "S11C-R3-retest"
R4_RETEST_STAGE = "S11C-R4-retest"
R5_RETEST_STAGE = "S11C-R5-retest"
R6_RETEST_STAGE = "S11C-R6-retest"
R7_RETEST_STAGE = "S11C-R7-retest"
R8_RETEST_STAGE = "S11C-R8-retest"
R9_RETEST_STAGE = "S11C-R9-retest"
R10_RETEST_STAGE = "S11C-R10-retest"
R11_RETEST_STAGE = "S11C-R11-retest"
R12_RETEST_STAGE = "S11C-R12-retest"
R13_RETEST_STAGE = "S11C-R13-retest"
R14_RETEST_STAGE = "S11C-R14-retest"
RETEST_STAGES = (
    R1_RETEST_STAGE,
    R2_RETEST_STAGE,
    R3_RETEST_STAGE,
    R4_RETEST_STAGE,
    R5_RETEST_STAGE,
    R6_RETEST_STAGE,
    R7_RETEST_STAGE,
    R8_RETEST_STAGE,
    R9_RETEST_STAGE,
    R10_RETEST_STAGE,
    R11_RETEST_STAGE,
    R12_RETEST_STAGE,
    R13_RETEST_STAGE,
    R14_RETEST_STAGE,
)
V2_RETEST_STAGES = tuple(f"S11C-{phase}" for phase in V2_RETEST_BATCHES)
AUTHORIZATION_STAGES = (
    "S06",
    "S07",
    "S08",
    "S09",
    "S10A",
    "S11A",
    "S11B",
    "S11C-preflight",
    "S11C-formal",
    "S11C-formal-v2",
    *RETEST_STAGES,
    *V2_RETEST_STAGES,
)


class Budget:
    def __init__(self, path: Path, limit: float, stage: str = "S06"):
        if stage not in AUTHORIZATION_STAGES:
            raise ValueError("Unsupported authorization stage")
        self.stage = stage
        ceiling = 10 if stage in {"S11C-formal", "S11C-formal-v2"} else 1
        if not 0 < limit <= ceiling:
            raise ValueError("Budget exceeds the supported stage ceiling")
        self.path, self.limit = path, limit
        self.state = (
            json.loads(path.read_text(encoding="utf-8"))
            if path.exists()
            else {
                "stage": stage,
                "budget_cny": limit,
                "price_source": PRICE_SOURCE,
                "price_checked_at": "2026-11-27"
                if stage in V2_RETEST_STAGES
                else "2026-11-21"
                if stage == "S11C-formal-v2"
                else "2026-11-20"
                if stage
                in {
                    R7_RETEST_STAGE,
                    R8_RETEST_STAGE,
                    R9_RETEST_STAGE,
                    R10_RETEST_STAGE,
                    R11_RETEST_STAGE,
                    R12_RETEST_STAGE,
                    R13_RETEST_STAGE,
                    R14_RETEST_STAGE,
                }
                else "2026-11-19"
                if stage in {R4_RETEST_STAGE, R5_RETEST_STAGE, R6_RETEST_STAGE}
                else "2026-11-18"
                if stage in RETEST_STAGES
                else "2026-11-16"
                if stage in {"S11C-preflight", "S11C-formal"}
                else "2026-11-15"
                if stage in {"S11A", "S11B"}
                else "2026-10-29"
                if stage in {"S09", "S10A"}
                else "2026-10-26",
                "estimate": "peak cache-miss upper estimate",
                "input_cny_per_million": INPUT_PRICE,
                "output_cny_per_million": OUTPUT_PRICE,
                "requests": [],
            }
        )
        if self.state["budget_cny"] != limit or self.state["stage"] != stage:
            raise ValueError("An existing ledger cannot change its authorization")
        self.save()

    def used(self):
        return sum(
            row.get("estimated_peak_cost_cny", row["reserved_cny"])
            for row in self.state["requests"]
        )

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.state["committed_upper_cny"] = self.used()
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.state, ensure_ascii=False, indent=2), encoding="utf-8")
        for attempt in range(4):
            try:
                temporary.replace(self.path)
                break
            except PermissionError:
                if attempt == 3:
                    raise
                time.sleep(0.02 * (attempt + 1))

    def reserve(self, raw: bytes, body: dict):
        if self.state.get("budget_exhausted"):
            raise ValueError("Stage budget exhausted before sending request")
        if (
            body.get("model") != "deepseek-flash"
            or body.get("thinking") != {"type": "disabled"}
            or self.stage == "S06"
            and body.get("tools")
            or body.get("stream")
            or len(raw) > 100000
            or not isinstance(body.get("max_tokens"), int)
            or not 1 <= body["max_tokens"] <= 3000
        ):
            raise ValueError("Request outside the authorized model bounds")
        input_bound = len(raw) + 4096
        reserved = (input_bound * INPUT_PRICE + body["max_tokens"] * OUTPUT_PRICE) / 1_000_000
        if self.used() + reserved > self.limit:
            if self.stage in {
                R3_RETEST_STAGE,
                R4_RETEST_STAGE,
                R5_RETEST_STAGE,
                R6_RETEST_STAGE,
                R7_RETEST_STAGE,
                R8_RETEST_STAGE,
                R9_RETEST_STAGE,
                R10_RETEST_STAGE,
                R11_RETEST_STAGE,
                R12_RETEST_STAGE,
                R13_RETEST_STAGE,
                R14_RETEST_STAGE,
                "S11C-formal-v2",
                *V2_RETEST_STAGES,
            }:
                self.state["budget_exhausted"] = True
                self.save()
            raise ValueError("Stage budget exhausted before sending request")
        row = {
            "id": str(uuid4()),
            "requested_at": datetime.now(UTC).isoformat(),
            "input_token_bound": input_bound,
            "max_output_tokens": body["max_tokens"],
            "reserved_cny": reserved,
            "status": "reserved",
        }
        self.state["requests"].append(row)
        self.save()
        return row

    def finish(self, row, body):
        usage = body.get("usage", {})
        incoming, outgoing = usage.get("prompt_tokens"), usage.get("completion_tokens")
        if (
            isinstance(incoming, int)
            and isinstance(outgoing, int)
            and 0 <= incoming <= row["input_token_bound"]
            and 0 <= outgoing <= row["max_output_tokens"]
        ):
            row.update(
                usage=usage,
                estimated_peak_cost_cny=(incoming * INPUT_PRICE + outgoing * OUTPUT_PRICE)
                / 1_000_000,
                status="usage_recorded",
                provider_response_id=body.get("id"),
                provider_model=body.get("model"),
            )
        else:
            row["status"] = "usage_unknown_reservation_retained"
        self.save()


def application(path: Path, limit: float, stage: str = "S06") -> FastAPI:
    settings = get_settings()
    token = os.environ.get("DEVPILOT_EVAL_GATEWAY_TOKEN", "")
    if (
        settings.llm_base_url != "https://api.deepseek.com"
        or settings.llm_model != "deepseek-flash"
        or len(token) < 24
    ):
        raise ValueError(
            "The S06 gateway requires the authorized official model and a local access token"
        )
    budget, guard = Budget(path, limit, stage), asyncio.Lock()

    @asynccontextmanager
    async def lifespan(app):
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(90, connect=10), trust_env=False
        ) as client:
            app.state.client = client
            yield

    app = FastAPI(lifespan=lifespan)

    @app.get("/health")
    async def health():
        return {"status": "ready", "stage": stage + "-budget-gateway"}

    @app.post("/chat/completions")
    async def complete(request: Request):
        if not hmac.compare_digest(request.headers.get("authorization", ""), "Bearer " + token):
            return JSONResponse({"error": "Unauthorized gateway client"}, status_code=401)
        raw = await request.body()
        try:
            body = json.loads(raw)
            if not isinstance(body, dict):
                raise TypeError("Invalid request object")
            async with guard:
                row = budget.reserve(raw, body)
        except (ValueError, TypeError):
            return JSONResponse(
                {"error": f"Request rejected by {stage} budget guard"}, status_code=429
            )
        try:
            response = await request.app.state.client.post(
                "https://api.deepseek.com/chat/completions",
                content=raw,
                headers={
                    "Authorization": "Bearer " + settings.llm_api_key.get_secret_value(),
                    "Content-Type": "application/json",
                },
            )
            value = response.json()
            async with guard:
                budget.finish(row, value)
            return JSONResponse(value, status_code=response.status_code)
        except (httpx.HTTPError, ValueError):
            async with guard:
                row["status"] = "transport_failed_reservation_retained"
                budget.save()
            return JSONResponse(
                {"error": "Upstream model temporarily unavailable"}, status_code=502
            )

    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-paid-calls", action="store_true")
    parser.add_argument("--budget-cny", type=float, required=True)
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--port", type=int, default=18263)
    parser.add_argument(
        "--stage",
        choices=AUTHORIZATION_STAGES,
        default="S06",
    )
    args = parser.parse_args()
    if not args.allow_paid_calls:
        parser.error("Explicit --allow-paid-calls is required")
    import uvicorn

    uvicorn.run(
        application(args.ledger, args.budget_cny, args.stage),
        host="127.0.0.1" if args.stage in (*RETEST_STAGES, *V2_RETEST_STAGES) else "0.0.0.0",
        port=args.port,
        access_log=False,
        log_level="warning",
    )
