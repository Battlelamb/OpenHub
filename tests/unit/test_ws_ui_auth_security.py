"""UI WebSocket auth regressions without app lifespan startup."""

import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from starlette.websockets import WebSocketDisconnect

from app.api.routes_ws_ui import websocket_ui_endpoint
from app.auth import dependencies, redis_cache
from app.auth.jwt_auth import create_access_token, verify_token
from app.config import get_settings


class FakeConnectionManager:
    def __init__(self):
        self.expiry = {}
        self.refresh_calls = []
        self.disconnected = []

    async def connect_ui(self, client_id, websocket, jwt_exp):
        self.expiry[client_id] = jwt_exp
        return True

    def refresh_ui_expiry(self, client_id, new_exp):
        self.refresh_calls.append((client_id, new_exp))
        self.expiry[client_id] = new_exp
        return True

    async def disconnect_ui(self, client_id):
        self.disconnected.append(client_id)
        self.expiry.pop(client_id, None)


class FakeWebSocket:
    def __init__(self, messages, connection_manager=None):
        self._messages = list(messages)
        self.app = SimpleNamespace(
            state=SimpleNamespace(
                connection_manager=connection_manager or FakeConnectionManager()
            )
        )
        self.accepted = False
        self.closed = []
        self.sent = []

    async def accept(self):
        self.accepted = True

    async def receive_text(self):
        if not self._messages:
            raise WebSocketDisconnect()
        return self._messages.pop(0)

    async def close(self, code=1000, reason=None):
        self.closed.append((code, reason))

    async def send_json(self, payload):
        self.sent.append(payload)


def _admin_token(subject="test-admin", expires_delta=None):
    return create_access_token(
        subject=subject,
        expires_delta=expires_delta,
        claims={"role": "admin", "agent_name": subject},
    )


async def test_ws_ui_auth_rejects_revoked_token(monkeypatch):
    """UI WebSocket auth must use the shared revocation guard."""
    monkeypatch.setattr(get_settings(), "redis_url", "redis://synthetic.invalid:6379")
    cache = SimpleNamespace(is_token_blacklisted=AsyncMock(return_value=True))
    factory = AsyncMock(return_value=cache)
    monkeypatch.setattr(redis_cache, "get_redis_cache", factory)
    websocket = FakeWebSocket([json.dumps({"token": _admin_token()})])

    await websocket_ui_endpoint(websocket)

    assert websocket.accepted is True
    assert websocket.closed == [(4001, "auth failed")]
    assert websocket.sent == []
    factory.assert_awaited_once()


async def test_ws_ui_refresh_rejects_revoked_replacement_token(monkeypatch):
    """A revoked renewal JWT must not extend an existing UI WS session."""
    monkeypatch.setattr(get_settings(), "redis_url", "redis://synthetic.invalid:6379")
    cache = SimpleNamespace(is_token_blacklisted=AsyncMock(side_effect=[False, True]))
    monkeypatch.setattr(redis_cache, "get_redis_cache", AsyncMock(return_value=cache))
    original_token = _admin_token(expires_delta=timedelta(minutes=5))
    replacement_token = _admin_token(expires_delta=timedelta(hours=2))
    original_exp = float(verify_token(original_token)["exp"])
    replacement_exp = float(verify_token(replacement_token)["exp"])
    assert replacement_exp > original_exp

    cm = FakeConnectionManager()
    websocket = FakeWebSocket(
        [
            json.dumps({"token": original_token}),
            json.dumps({"type": "refresh_token", "token": replacement_token}),
            json.dumps({"type": "ping"}),
        ],
        cm,
    )

    await websocket_ui_endpoint(websocket)

    assert websocket.sent[0]["event"] == "connected"
    assert websocket.sent[1]["event"] == "pong"
    assert cm.refresh_calls == []
    assert cm.disconnected == ["test-admin"]
    assert cache.is_token_blacklisted.await_count == 2


@pytest.mark.parametrize("state", [None, "offline", "online"])
async def test_ws_ui_requires_active_agent(monkeypatch, state):
    monkeypatch.setattr(dependencies.settings, "redis_url", "")
    row = (
        None
        if state is None
        else {"id": "synthetic-agent", "agent_name": "synthetic-agent", "status": state}
    )
    db = SimpleNamespace(fetch_one=Mock(return_value=row), execute=Mock())
    monkeypatch.setattr(dependencies, "get_database", lambda: db)
    bearer = create_access_token(
        "synthetic-agent", claims={"role": "agent", "agent_name": "synthetic-agent"}
    )
    websocket = FakeWebSocket([json.dumps({"token": bearer})])
    await websocket_ui_endpoint(websocket)
    if state == "online":
        assert websocket.sent[0]["event"] == "connected"
        assert websocket.sent[0]["data"]["role"] == "agent"
        assert websocket.closed == []
    else:
        assert websocket.closed == [(4001, "auth failed")]
        assert websocket.sent == []
        db.execute.assert_not_called()


@pytest.mark.parametrize("same_subject", [True, False])
async def test_ws_ui_renewal_is_bound_to_original_subject(monkeypatch, same_subject):
    monkeypatch.setattr(dependencies.settings, "redis_url", "")
    original = _admin_token(expires_delta=timedelta(minutes=5))
    replacement = _admin_token(
        subject="test-admin" if same_subject else "different-admin",
        expires_delta=timedelta(hours=2),
    )
    cm = FakeConnectionManager()
    websocket = FakeWebSocket(
        [
            json.dumps({"token": original}),
            json.dumps({"type": "refresh_token", "token": replacement}),
            json.dumps({"type": "ping"}),
        ],
        cm,
    )
    await websocket_ui_endpoint(websocket)
    expected = (
        [("test-admin", float(verify_token(replacement)["exp"]))]
        if same_subject
        else []
    )
    assert cm.refresh_calls == expected
    assert websocket.sent[0]["event"] == "connected"
    assert websocket.sent[1]["event"] == "pong"
    assert cm.disconnected == ["test-admin"]


async def test_ws_ui_rejects_revocation_outage(monkeypatch):
    monkeypatch.setattr(
        dependencies.settings, "redis_url", "redis://synthetic.invalid:6379"
    )
    monkeypatch.setattr(
        redis_cache,
        "get_redis_cache",
        AsyncMock(side_effect=ConnectionError("synthetic outage")),
    )
    websocket = FakeWebSocket([json.dumps({"token": _admin_token()})])
    await websocket_ui_endpoint(websocket)
    assert websocket.closed == [(4001, "auth failed")]
    assert websocket.sent == []
