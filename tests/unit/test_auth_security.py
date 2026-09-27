"""Bounded auth regressions: synthetic keys, disposable SQLite and fake Redis only."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.auth import redis_cache
from app.auth.api_keys import APIKeyManager, APIKeyType
from app.auth.jwt_auth import (
    create_access_token,
    create_agent_tokens,
    create_refresh_token,
    verify_token,
)
from app.config import get_settings
from app.database.connection import get_database
from app.limiter import limiter


@pytest.fixture(autouse=True)
def isolated_auth(test_client, monkeypatch):
    monkeypatch.setattr(limiter, "enabled", False)
    monkeypatch.setattr(get_settings(), "redis_url", "")


@pytest.fixture
def agent_record():
    db = get_database()
    agent_id = "security-" + uuid4().hex
    now = datetime.now(timezone.utc).isoformat()
    db.execute(
        """INSERT INTO agents (id, agent_name, capabilities, status, labels,
           created_at, updated_at, last_heartbeat)
           VALUES (:id, :id, '[]', 'online', '{}', :now, :now, :now)""",
        {"id": agent_id, "now": now},
    )
    yield agent_id
    db.execute("DELETE FROM agents WHERE id = :id", {"id": agent_id})


def make_key(agent_id, key_type=APIKeyType.AGENT):
    return APIKeyManager(get_database()).create_api_key(
        name="display-name-is-not-an-identity",
        key_type=key_type,
        scopes=["task:read"]
        + (["acn:agent_read"] if key_type == APIKeyType.AGENT else []),
        metadata={"agent_id": agent_id},
    )


@pytest.mark.parametrize("state", ["online", "idle", "busy"])
def test_login_requires_matching_active_identity(test_client, agent_record, state):
    get_database().execute(
        "UPDATE agents SET status = :status WHERE id = :id",
        {"status": state, "id": agent_record},
    )
    key = make_key(agent_record)
    response = test_client.post(
        "/v1/auth/agent/login",
        json={"agent_name": agent_record},
        headers={"X-API-Key": key["api_key"]},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["agent_id"] == agent_record
    assert body["role"] == "agent"
    assert body["token_type"] == "bearer"
    assert body["expires_in"] == get_settings().jwt_access_token_expire_minutes * 60
    assert "tasks:claim" in body["permissions"]
    assert verify_token(body["access_token"])["sub"] == agent_record
    assert verify_token(body["refresh_token"], "refresh")["sub"] == agent_record


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "invalid",
        "wrong-agent",
        "unbound",
        "named-only",
        "revoked",
        "expired",
        "readonly",
        "service",
        "admin",
        "body-only",
        "unknown-name",
    ],
)
def test_login_rejects_unproven_identity(test_client, agent_record, case):
    db = get_database()
    key_type = (
        APIKeyType(case)
        if case in {"readonly", "service", "admin"}
        else APIKeyType.AGENT
    )
    key = make_key(agent_record, key_type)
    headers = {"X-API-Key": key["api_key"]}
    body = {"agent_name": agent_record}
    if case in {"missing", "body-only"}:
        headers = {}
        if case == "body-only":
            body["api_key"] = key["api_key"]
    elif case == "invalid":
        headers["X-API-Key"] = "oh_synthetic_invalid_key"
    elif case == "wrong-agent":
        db.execute(
            "UPDATE api_keys SET metadata = :metadata WHERE id = :id",
            {
                "metadata": '{"agent_id":"another-agent"}',
                "id": key["key_id"],
            },
        )
    elif case in {"unbound", "named-only"}:
        db.execute(
            "UPDATE api_keys SET metadata = '{}', name = :name WHERE id = :id",
            {
                "name": agent_record if case == "named-only" else "unbound",
                "id": key["key_id"],
            },
        )
    elif case == "revoked":
        assert APIKeyManager(db).revoke_api_key(key["key_id"], revoked_by="test")
    elif case == "expired":
        db.execute(
            "UPDATE api_keys SET expires_at = '2000-01-01' WHERE id = :id",
            {"id": key["key_id"]},
        )
    elif case == "unknown-name":
        body["agent_name"] = "missing-agent"
    before = dict(
        db.fetch_one("SELECT * FROM agents WHERE id = :id", {"id": agent_record})
    )
    response = test_client.post("/v1/auth/agent/login", json=body, headers=headers)
    assert response.status_code == 401
    assert "access_token" not in response.json()
    assert (
        dict(db.fetch_one("SELECT * FROM agents WHERE id = :id", {"id": agent_record}))
        == before
    )


@pytest.mark.parametrize("state", ["offline", "error"])
@pytest.mark.parametrize("operation", ["login", "refresh"])
def test_inactive_identity_cannot_start_or_refresh_session(
    test_client, agent_record, state, operation
):
    db = get_database()
    key = make_key(agent_record)
    tokens = create_agent_tokens(agent_record, agent_record)
    db.execute(
        "UPDATE agents SET status = :status WHERE id = :id",
        {"status": state, "id": agent_record},
    )
    if operation == "login":
        response = test_client.post(
            "/v1/auth/agent/login",
            json={"agent_name": agent_record},
            headers={"X-API-Key": key["api_key"]},
        )
    else:
        response = test_client.post(
            "/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
        )
    assert response.status_code == 403
    assert (
        db.fetch_one("SELECT status FROM agents WHERE id = :id", {"id": agent_record})[
            "status"
        ]
        == state
    )


def test_missing_identity_cannot_refresh(test_client):
    tokens = create_agent_tokens("missing-agent", "missing-agent")
    response = test_client.post(
        "/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    )
    assert response.status_code == 401


@pytest.mark.parametrize("role", [None, "agent", "readonly"])
def test_admin_subject_prefix_does_not_grant_admin(test_client, agent_record, role):
    prefixed = "admin-" + agent_record
    db = get_database()
    db.execute(
        "UPDATE agents SET id = :new WHERE id = :old",
        {"new": prefixed, "old": agent_record},
    )
    try:
        claims = {"agent_name": agent_record}
        if role is not None:
            claims["role"] = role
        token = create_access_token(prefixed, claims=claims)
        headers = {"Authorization": "Bearer " + token}
        me = test_client.get("/v1/auth/me", headers=headers)
        assert me.status_code == 200
        assert me.json()["role"] == (role or "agent")
        assert (
            test_client.post("/v1/acn/dashboard/invite", headers=headers).status_code
            == 403
        )
        tokens = create_agent_tokens(prefixed, agent_record, role=role or "agent")
        refreshed = test_client.post(
            "/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
        )
        assert refreshed.status_code == 200
        assert refreshed.json()["role"] == (role or "agent")
    finally:
        db.execute(
            "UPDATE agents SET id = :old WHERE id = :new",
            {"new": prefixed, "old": agent_record},
        )


@pytest.mark.parametrize("subject", ["admin-legacy", "ordinary-legacy"])
def test_roleless_refresh_requires_new_login(test_client, agent_record, subject):
    token = create_refresh_token(
        agent_record if subject == "ordinary-legacy" else subject
    )
    response = test_client.post("/v1/auth/refresh", json={"refresh_token": token})
    assert response.status_code == 401


@pytest.mark.parametrize("role", ["agent", "readonly", "admin"])
def test_refresh_preserves_signed_role(test_client, agent_record, role):
    tokens = create_agent_tokens(agent_record, agent_record, role=role)
    response = test_client.post(
        "/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["role"] == role
    assert verify_token(body["access_token"])["role"] == role
    assert verify_token(body["refresh_token"], "refresh")["role"] == role
    if role == "readonly":
        assert "tasks:claim" not in body["permissions"]


@pytest.mark.parametrize("endpoint", ["me", "refresh", "admin", "dlq"])
@pytest.mark.parametrize(
    "outcome,expected",
    [
        ("clear", 200),
        ("revoked", 401),
        ("lookup-failure", 503),
        ("factory-failure", 503),
        ("import-failure", 503),
        ("redis-outage", 503),
    ],
)
def test_revocation_enforced_at_jwt_boundaries(
    test_client, monkeypatch, endpoint, outcome, expected
):
    monkeypatch.setattr(get_settings(), "redis_url", "redis://synthetic.invalid:6379")
    cache = SimpleNamespace(
        is_token_blacklisted=AsyncMock(return_value=outcome == "revoked")
    )
    factory = AsyncMock(return_value=cache)
    if outcome == "lookup-failure":
        cache.is_token_blacklisted.side_effect = RuntimeError("synthetic lookup outage")
    elif outcome == "factory-failure":
        factory.side_effect = RuntimeError("synthetic factory outage")
    elif outcome == "import-failure":
        factory.side_effect = ImportError("synthetic unavailable Redis module")
    elif outcome == "redis-outage":
        cache = redis_cache.RedisTokenCache()
        monkeypatch.setattr(
            cache,
            "_get_redis",
            AsyncMock(side_effect=ConnectionError("synthetic connection outage")),
        )
        factory.return_value = cache
    monkeypatch.setattr(redis_cache, "get_redis_cache", factory)
    tokens = create_agent_tokens("admin-security-test", "test-admin", role="admin")
    if endpoint == "refresh":
        response = test_client.post(
            "/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
        )
    else:
        headers = {"Authorization": "Bearer " + tokens["access_token"]}
        if endpoint == "admin":
            response = test_client.post("/v1/acn/dashboard/invite", headers=headers)
        else:
            response = test_client.get(
                "/v1/auth/me" if endpoint == "me" else "/v1/dlq/", headers=headers
            )
    assert response.status_code == expected
    if expected != 200:
        assert "access_token" not in response.json()
    factory.assert_awaited_once()


def test_explicitly_disabled_redis_is_optional(test_client, monkeypatch):
    factory = AsyncMock(
        side_effect=AssertionError("disabled Redis must not be contacted")
    )
    monkeypatch.setattr(redis_cache, "get_redis_cache", factory)
    tokens = create_agent_tokens("admin-disabled-redis", "test-admin", role="admin")
    response = test_client.get(
        "/v1/auth/me", headers={"Authorization": "Bearer " + tokens["access_token"]}
    )
    assert response.status_code == 200
    response = test_client.post(
        "/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    )
    assert response.status_code == 200
    factory.assert_not_awaited()


def test_normal_api_key_clients_do_not_depend_on_redis(
    test_client, monkeypatch, agent_record
):
    monkeypatch.setattr(get_settings(), "redis_url", "redis://synthetic.invalid:6379")
    factory = AsyncMock(
        side_effect=AssertionError("API-key clients do not need JWT revocation")
    )
    monkeypatch.setattr(redis_cache, "get_redis_cache", factory)
    key = make_key(agent_record)
    response = test_client.get("/v1/acn/agents", headers={"X-API-Key": key["api_key"]})
    assert response.status_code == 200
    factory.assert_not_awaited()


def test_dlq_legacy_admin_key_still_works_during_redis_outage(test_client, monkeypatch):
    monkeypatch.setattr(get_settings(), "acn_admin_key", "synthetic-admin-key")
    monkeypatch.setattr(get_settings(), "redis_url", "redis://synthetic.invalid:6379")
    factory = AsyncMock(side_effect=AssertionError("admin key is not a JWT"))
    monkeypatch.setattr(redis_cache, "get_redis_cache", factory)
    response = test_client.get(
        "/v1/dlq/", headers={"X-Admin-Key": "synthetic-admin-key"}
    )
    assert response.status_code == 200
    factory.assert_not_awaited()


async def test_stored_refresh_blacklist_entry_is_enforced(test_client, monkeypatch):
    """Exercise the real blacklist read/write methods, without a Redis server."""
    monkeypatch.setattr(get_settings(), "redis_url", "redis://synthetic.invalid:6379")
    entries = {}
    client = SimpleNamespace(
        setex=AsyncMock(
            side_effect=lambda key, ttl, value: entries.__setitem__(key, value)
        ),
        exists=AsyncMock(side_effect=lambda key: key in entries),
        delete=AsyncMock(return_value=1),
    )
    cache = redis_cache.RedisTokenCache()
    monkeypatch.setattr(cache, "_get_redis", AsyncMock(return_value=client))
    monkeypatch.setattr(redis_cache, "get_redis_cache", AsyncMock(return_value=cache))
    tokens = create_agent_tokens("admin-stored-revocation", "test-admin", role="admin")
    assert await cache.blacklist_token(tokens["refresh_token"], reason="synthetic-test")
    response = test_client.post(
        "/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    )
    assert response.status_code == 401


@pytest.mark.parametrize("role", ["agent", "admin"])
@pytest.mark.parametrize("outcome", ["ok", "false", "error", "write-error", "disabled"])
def test_logout_requires_confirmed_revocation(
    test_client, monkeypatch, agent_record, role, outcome, capfd
):
    """Use real cache methods over fake Redis; no success before persisted denial."""
    monkeypatch.setattr(
        get_settings(),
        "redis_url",
        "" if outcome == "disabled" else "redis://synthetic.invalid:6379",
    )
    entries = {}
    client = SimpleNamespace(
        setex=AsyncMock(
            side_effect=lambda key, ttl, value: entries.__setitem__(key, value)
        ),
        exists=AsyncMock(side_effect=lambda key: key in entries),
        delete=AsyncMock(return_value=1),
    )
    cache = redis_cache.RedisTokenCache()
    monkeypatch.setattr(cache, "_get_redis", AsyncMock(return_value=client))
    factory = AsyncMock(return_value=cache)
    monkeypatch.setattr(redis_cache, "get_redis_cache", factory)
    subject = agent_record if role == "agent" else "admin-synthetic-logout"
    bearer = create_agent_tokens(subject, subject, role=role)["access_token"]
    if outcome == "false":
        monkeypatch.setattr(cache, "blacklist_token", AsyncMock(return_value=False))
    elif outcome == "error":
        # Even a backend exception containing credentials must not leak into logs.
        monkeypatch.setattr(
            cache,
            "blacklist_token",
            AsyncMock(side_effect=RuntimeError("synthetic failure " + bearer)),
        )
    if outcome == "write-error":
        client.setex.side_effect = RuntimeError("synthetic write failure " + bearer)
    headers = {"Authorization": "Bearer " + bearer}
    response = test_client.post("/v1/auth/logout", headers=headers)
    assert response.status_code == (200 if outcome == "ok" else 503)
    state = get_database().fetch_one(
        "SELECT status FROM agents WHERE id = :id", {"id": agent_record}
    )["status"]
    assert state == ("offline" if outcome == "ok" and role == "agent" else "online")
    if outcome == "ok":
        assert entries
        assert test_client.get("/v1/auth/me", headers=headers).status_code == 401
    else:
        assert entries == {}
        assert "Logout successful" not in response.text
        assert test_client.get("/v1/auth/me", headers=headers).status_code == 200
    if outcome == "disabled":
        factory.assert_not_awaited()
    assert bearer not in response.text
    assert bearer not in capfd.readouterr().out


@pytest.mark.parametrize("authorization", [None, "Bearer not-a-jwt", "Basic dummy"])
def test_logout_requires_bearer_proof(test_client, monkeypatch, authorization):
    factory = AsyncMock(side_effect=AssertionError("must reject before Redis access"))
    monkeypatch.setattr(redis_cache, "get_redis_cache", factory)
    headers = {} if authorization is None else {"Authorization": authorization}
    response = test_client.post("/v1/auth/logout", headers=headers)
    assert response.status_code == 401
    factory.assert_not_awaited()
