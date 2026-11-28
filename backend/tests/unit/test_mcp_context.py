import base64
import hashlib
import hmac
import json
from uuid import uuid4

import pytest
from pydantic import ValidationError

from devpilot.errors import AppError
from devpilot.mcp.context import READ_TOOLS, WRITE_TOOL, Capability, sign, verify

KEY = b"deterministic-mcp-test-key-32-bytes"


def capability(**changes):
    return Capability(
        session_id=uuid4(),
        run_id=uuid4(),
        job_id=uuid4(),
        actor_id=uuid4(),
        space_id=uuid4(),
        allowed_tools=READ_TOOLS,
        execution_generation=1,
        dispatch_generation=1,
        lease_backend_pid=123,
        issued_at=1000,
        expires_at=1900,
        **changes,
    )


def test_fixed_hmac_capability_roundtrip_and_expiration():
    claims = capability()
    token = sign(claims, KEY)
    assert verify(token, KEY, now=1001) == claims
    for current in (990, 1900, 2000):
        with pytest.raises(AppError) as error:
            verify(token, KEY, now=current)
        assert error.value.code == "MCP_CONTEXT_EXPIRED"


@pytest.mark.parametrize(
    "mode", ["tamper", "wrong_key", "non_ascii", "oversized", "algorithm", "extra_actor"]
)
def test_invalid_context_never_echoes_credentials(mode):
    token = sign(capability(), KEY)
    supplied = KEY
    if mode == "tamper":
        token = token[:-1] + ("0" if token[-1] != "0" else "1")
    elif mode == "wrong_key":
        supplied = b"a-different-signing-key-32-bytes!!"
    elif mode == "non_ascii":
        token = "非法能力.签名"
    elif mode == "oversized":
        token = "x" * 5000
    else:
        body = capability().model_dump(mode="json")
        body["algorithm" if mode == "algorithm" else "user_id"] = "none"
        encoded = base64.urlsafe_b64encode(json.dumps(body).encode()).rstrip(b"=")
        token = encoded.decode() + "." + hmac.new(KEY, encoded, hashlib.sha256).hexdigest()
    with pytest.raises(AppError) as error:
        verify(token, supplied, now=1001)
    assert error.value.code == "MCP_CONTEXT_INVALID"
    assert token not in str(error.value)


def test_write_capability_is_separate_and_requires_bound_approval():
    read = capability().model_dump()
    for changes in [
        {"allowed_tools": (WRITE_TOOL,)},
        {
            "allowed_tools": (*READ_TOOLS, WRITE_TOOL),
            "approval_id": uuid4(),
            "payload_hash": "a" * 64,
        },
        {"approval_id": uuid4(), "payload_hash": "a" * 64},
        {"allowed_tools": (READ_TOOLS[0], READ_TOOLS[0])},
        {"expires_at": 2000},
    ]:
        with pytest.raises(ValidationError):
            Capability.model_validate({**read, **changes})
    valid = Capability.model_validate(
        {**read, "allowed_tools": (WRITE_TOOL,), "approval_id": uuid4(), "payload_hash": "a" * 64}
    )
    assert verify(sign(valid, KEY), KEY, now=1001).approval_id == valid.approval_id
    with pytest.raises(ValueError):
        sign(valid, b"short")
