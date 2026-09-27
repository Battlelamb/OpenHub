"""Offline Pi Hub contract/security tests. No runtime env, services or providers."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
import json
import secrets
import subprocess
from unittest.mock import AsyncMock
import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from app.auth.api_keys import APIKeyManager, APIKeyType
from app.auth.jwt_auth import create_access_token
from app.config import get_settings
from app.database.connection import Database, get_database
from app.database.models import Base
from app.database.repositories.tasks import TaskRepository
from app.models.pi_hub import PairingStart, TaskSubmit, canonical, digest
from app.models.tasks import TaskClaim, TaskComplete, TaskFail, TaskUpdate
from app.services.pi_hub_service import PiHubService
from app.services.pi_profile_catalog import PiProfileCatalog
from app.services.task_service import TaskService
from app.api import (
    routes_pi_hub,
    routes_acn,
    routes_tasks,
    routes_auth,
    routes_search,
    routes_websocket,
)
from app.auth import dependencies
from app.limiter import limiter
from app.middleware import setup_error_handlers

ORIGIN = "https://hub.example.test"


@pytest.fixture(params=["sqlite", "libsql"])
def hub(tmp_path, monkeypatch, request):
    settings = get_settings()
    monkeypatch.setattr(settings, "pi_hub_public_origin", ORIGIN)
    monkeypatch.setattr(settings, "pi_hub_allow_loopback", False)
    monkeypatch.setattr(limiter, "enabled", False)
    path = tmp_path / "db.sqlite"
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    engine.dispose()
    db = Database(str(path))
    if request.param == "libsql":
        # Real installed libSQL driver + actual commit/rollback, tuple cursors
        # and positional parameter adapter. Never configured Turso credentials.
        import app.database.connection as conn_module

        libsql = pytest.importorskip("libsql_experimental")
        connect = libsql.connect
        monkeypatch.setattr(
            conn_module.libsql,
            "connect",
            lambda *a, **k: connect(str(path), isolation_level=None),
        )
        db._use_turso = True
        db._turso_url = "http://offline.invalid"
        db._turso_token = "synthetic-offline-test"
    for module in (
        routes_acn,
        routes_tasks,
        routes_auth,
        routes_websocket,
        dependencies,
    ):
        monkeypatch.setattr(module, "get_database", lambda: db)
    app = FastAPI()
    app.state.limiter = limiter
    for router in (
        routes_pi_hub.router,
        routes_acn.router,
        routes_tasks.router,
        routes_auth.router,
        routes_search.router,
        routes_websocket.router,
    ):
        app.include_router(router)
    app.dependency_overrides[get_database] = lambda: db
    setup_error_handlers(app)
    client = TestClient(app, base_url=ORIGIN, raise_server_exceptions=False)
    admin = {
        "Authorization": "Bearer "
        + create_access_token("pi-test-admin", claims={"role": "admin"})
    }
    ctx = SimpleNamespace(
        db=db, client=client, svc=PiHubService(db), admin=admin, path=path
    )
    yield ctx
    client.close()
    db.close_all_connections()


def pairing(hub, name="Laptop"):
    verifier = secrets.token_urlsafe(32)
    data = PairingStart(
        name=name,
        challenge=hashlib.sha256(verifier.encode()).hexdigest(),
        origin=ORIGIN,
    )
    p = hub.svc.start_pairing(data, secrets.token_hex(8))
    return p, verifier


def enroll(hub, name="Laptop"):
    p, verifier = pairing(hub, name)
    hub.svc.decide_pairing(p["request_id"], "approve", "admin")
    connected = hub.svc.redeem(p["request_id"], verifier)
    key = connected["api_key"]
    info = APIKeyManager(hub.db).validate_api_key(key, "pi:device")
    return SimpleNamespace(
        key=key,
        headers={"X-API-Key": key},
        device=connected["device"],
        identity={**info["metadata"], "key_id": info["key_id"]},
        pairing=p,
        verifier=verifier,
    )


def body(target, **changes):
    snapshot = "PRIVATE-SNAPSHOT-unique: review only. 🌍"
    data = dict(
        request_id=secrets.token_hex(16),
        target=target.device["device_id"],
        goal="PRIVATE-GOAL",
        snapshot=snapshot,
        snapshot_sha256=hashlib.sha256(snapshot.encode()).hexdigest(),
        model="vendor/model:free",
        profile_revision="a" * 40,
    )
    return TaskSubmit(**(data | changes))


def submitted(hub):
    sender, target, stranger = (
        enroll(hub, "Sender"),
        enroll(hub, "Target"),
        enroll(hub, "Stranger"),
    )
    b = body(target)
    task = hub.svc.submit(sender.identity, b)
    return sender, target, stranger, b, task


def test_pairing_http_approval_and_one_time_delivery(hub, capsys):
    c = hub.client
    p, verifier = pairing(hub)
    assert (
        p["approval_url"] == ORIGIN + "/dashboard/pi-devices?pairing=" + p["request_id"]
    )
    assert verifier not in canonical(p)
    rid = p["request_id"]
    assert c.get("/v1/pi-hub/info").json()["version"] == 2
    assert c.get(f"/v1/pi-hub/admin/pairings/{rid}").status_code == 401
    details = c.get(f"/v1/pi-hub/admin/pairings/{rid}", headers=hub.admin).json()
    assert (
        details["name"] == "Laptop"
        and details["origin"] == ORIGIN
        and details["scopes"] == ["pi:device"]
    )
    assert "challenge" not in details
    path = f"/v1/pi-hub/pairings/{rid}/redeem"
    assert c.post(path, json={"verifier": verifier}).json() == {"status": "pending"}
    assert c.post(path, json={"verifier": "wrong" * 10}).status_code == 403
    assert c.post(
        f"/v1/pi-hub/admin/pairings/{rid}/approve", headers=hub.admin
    ).json() == {"status": "approved"}
    res = c.post(path, json={"verifier": verifier})
    assert res.status_code == 200 and res.headers["cache-control"] == "no-store"
    data = res.json()
    assert data["status"] == "connected"
    assert c.post(path, json={"verifier": verifier}).json() == {"status": "consumed"}
    headers = {"X-API-Key": data["api_key"]}
    assert c.get("/v1/pi-hub/me", headers=headers).json()["device"] == data["device"]
    for table in (
        "pi_pairings",
        "pi_devices",
        "api_keys",
        "agents",
        "acn_nodes",
        "remote_agent_mappings",
    ):
        stored = canonical(
            [dict(r) for r in hub.db.fetch_all(f"SELECT * FROM {table}")]
        )
        assert data["api_key"] not in stored and verifier not in stored
    assert data["api_key"] not in capsys.readouterr().out


def test_pairing_expiry_denial_restart_and_lost_response_revoke(hub):
    p, verifier = pairing(hub)
    rid = p["request_id"]
    hub.db.execute(
        "UPDATE pi_pairings SET expires_at=:time WHERE id=:id",
        {"time": int(time.time()) - 1, "id": rid},
    )
    assert hub.svc.decide_pairing(rid, "approve", "admin") == {"status": "expired"}
    assert PiHubService(hub.db).redeem(rid, verifier) == {"status": "expired"}
    p, verifier = pairing(hub)
    hub.svc.decide_pairing(p["request_id"], "deny", "admin")
    assert PiHubService(hub.db).redeem(p["request_id"], verifier) == {
        "status": "denied"
    }
    d = enroll(hub)
    assert PiHubService(hub.db).redeem(d.pairing["request_id"], d.verifier) == {
        "status": "consumed"
    }
    assert (
        hub.client.post(
            f"/v1/pi-hub/admin/pairings/{d.pairing['request_id']}/revoke",
            headers=hub.admin,
        ).status_code
        == 200
    )
    assert hub.client.get("/v1/pi-hub/me", headers=d.headers).status_code == 401
    assert hub.db.fetch_one("SELECT COUNT(*) AS n FROM pi_devices")["n"] == 1


def test_atomic_pairing_parallel_and_rollback(hub, monkeypatch):
    p, verifier = pairing(hub)
    rid = p["request_id"]
    hub.svc.decide_pairing(rid, "approve", "admin")
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(
            pool.map(lambda _: PiHubService(hub.db).redeem(rid, verifier), range(2))
        )
    assert sorted(r["status"] for r in responses) == ["connected", "consumed"]
    for table in (
        "pi_devices",
        "agents",
        "acn_nodes",
        "remote_agent_mappings",
        "api_keys",
    ):
        assert hub.db.fetch_one(f"SELECT COUNT(*) AS n FROM {table}")["n"] == 1
    p, verifier = pairing(hub)
    hub.svc.decide_pairing(p["request_id"], "approve", "admin")
    real = APIKeyManager.create_api_key

    def fail_after_key(self, **kwargs):
        real(self, **kwargs)
        raise RuntimeError("synthetic persistence interruption")

    monkeypatch.setattr(APIKeyManager, "create_api_key", fail_after_key)
    with pytest.raises(RuntimeError):
        hub.svc.redeem(p["request_id"], verifier)
    assert hub.svc.pairing_details(p["request_id"])["status"] == "approved"
    for table in (
        "pi_devices",
        "agents",
        "acn_nodes",
        "remote_agent_mappings",
        "api_keys",
    ):
        assert hub.db.fetch_one(f"SELECT COUNT(*) AS n FROM {table}")["n"] == 1


def test_persistent_pairing_limits_and_origin(hub):
    p, verifier = pairing(hub)
    for _ in range(20):
        with pytest.raises(HTTPException) as exc:
            PiHubService(hub.db).redeem(p["request_id"], "wrong" * 10)
        assert exc.value.status_code == 403
    with pytest.raises(HTTPException) as exc:
        PiHubService(hub.db).redeem(p["request_id"], verifier)
    assert exc.value.status_code == 429
    c = hub.client
    assert (
        c.post(
            "/v1/pi-hub/pairings",
            json={
                "name": "Laptop",
                "challenge": "a" * 64,
                "origin": "https://evil.test",
            },
        ).status_code
        == 400
    )
    assert (
        c.post(
            "/v1/pi-hub/pairings", content="{}", headers={"Content-Type": "text/html"}
        ).status_code
        == 415
    )
    assert (
        c.post(
            "/v1/pi-hub/pairings",
            content="x" * 262145,
            headers={"Content-Type": "application/json"},
        ).status_code
        == 413
    )
    data = PairingStart(name="Laptop", challenge="a" * 64, origin=ORIGIN)
    for _ in range(20):
        hub.svc.start_pairing(data, "bounded-rate")
    with pytest.raises(HTTPException) as exc:
        PiHubService(hub.db).start_pairing(data, "bounded-rate")
    assert exc.value.status_code == 429


def test_key_isolation_all_legacy_consumers_and_no_jwt(hub):
    d = enroll(hub)
    manager = APIKeyManager(hub.db)
    for scope in (
        None,
        "",
        "task:read",
        "acn:task_submit",
        "agent:heartbeat",
        "system:admin",
        "pi:unknown",
    ):
        assert manager.validate_api_key(d.key, scope) is None
    assert manager.validate_api_key(d.key, "pi:device")["key_type"] == "pi_device"
    c = hub.client
    assert (
        c.post(
            "/v1/auth/agent/login",
            headers=d.headers,
            json={"agent_name": "pi-" + d.device["device_id"]},
        ).status_code
        == 401
    )
    for path in ("/v1/acn/tasks/poll", "/v1/acn/agents", "/v1/search?q=test"):
        assert c.get(path, headers=d.headers).status_code in (401, 403, 405)
    from app.auth.api_key_deps import require_api_key
    from app.api.routes_acn import _require_api_key

    with pytest.raises(HTTPException):
        require_api_key(d.key, hub.db)
    ws = AsyncMock()
    asyncio.run(routes_websocket.websocket_endpoint(ws, d.key))
    ws.close.assert_awaited_once()
    ws.accept.assert_not_called()
    # A legacy key cannot impersonate a device even if an admin gave it pi scope.
    key = manager.create_api_key(
        name="legacy", key_type=APIKeyType.ADMIN, scopes=["pi:device"]
    )
    assert (
        c.get("/v1/pi-hub/me", headers={"X-API-Key": key["api_key"]}).status_code == 401
    )
    hub.db.execute(
        "UPDATE api_keys SET metadata='{}' WHERE id=:id", {"id": d.identity["key_id"]}
    )
    assert c.get("/v1/pi-hub/me", headers=d.headers).status_code == 401


def test_self_and_admin_revocation(hub):
    a, b = enroll(hub), enroll(hub)
    c = hub.client
    assert len(c.get("/v1/pi-hub/devices", headers=a.headers).json()["devices"]) == 2
    assert (
        c.post(
            f"/v1/pi-hub/admin/devices/{b.device['device_id']}/revoke",
            headers=a.headers,
        ).status_code
        == 401
    )
    assert c.post("/v1/pi-hub/disconnect", headers=a.headers).json() == {
        "revoked": True
    }
    assert c.get("/v1/pi-hub/me", headers=a.headers).status_code == 401
    assert c.get("/v1/pi-hub/me", headers=b.headers).status_code == 200
    for _ in range(2):
        assert c.post(
            f"/v1/pi-hub/admin/devices/{b.device['device_id']}/revoke",
            headers=hub.admin,
        ).json() == {"revoked": True}
    assert c.get("/v1/pi-hub/me", headers=b.headers).status_code == 401


def test_snapshot_task_http_participant_isolation_and_result(hub, capsys):
    sender, target, stranger, b, task = submitted(hub)
    tid = task["task_id"]
    c = hub.client
    base = "/v1/pi-hub/tasks/" + tid
    assert c.get(base, headers=stranger.headers).status_code == 404
    assert c.get("/v1/pi-hub/tasks", headers=stranger.headers).json() == {"tasks": []}
    assert (
        c.get(
            "/v1/pi-hub/tasks/by-request/" + b.request_id, headers=target.headers
        ).status_code
        == 404
    )
    assert (
        c.get(
            "/v1/pi-hub/tasks/by-request/" + b.request_id, headers=sender.headers
        ).json()
        == task
    )
    admin_task = c.get(base, headers=hub.admin).json()
    assert admin_task.pop("review_sha256") is None
    assert admin_task == task
    assert task["status"] == "queued"
    assert task["consent_sha256"] == digest(
        {
            k: task[k]
            for k in (
                "sender",
                "target",
                "goal",
                "snapshot_sha256",
                "model",
                "profile_revision",
            )
        }
    )
    consent = {"consent_sha256": task["consent_sha256"]}
    assert (
        c.post(base + "/claim", json=consent, headers=sender.headers).status_code == 403
    )
    assert (
        c.post(
            base + "/claim", json={"consent_sha256": "b" * 64}, headers=target.headers
        ).status_code
        == 409
    )
    assert (
        c.post(base + "/start", json=consent, headers=target.headers).status_code == 409
    )
    for action, expected in (
        ("claim", "claimed"),
        ("claim", "claimed"),
        ("start", "running"),
        ("start", "running"),
    ):
        r = c.post(base + "/" + action, json=consent, headers=target.headers)
        assert r.status_code == 200, r.text
        assert r.json()["status"] == expected
    result = dict(
        text="PRIVATE-RESULT",
        usage={"input": 10, "output": 4},
        model=b.model,
        provider="openrouter",
    )
    assert (
        c.post(
            base + "/complete", json={"result": result}, headers=stranger.headers
        ).status_code
        == 404
    )
    for _ in range(2):
        r = c.post(base + "/complete", json={"result": result}, headers=target.headers)
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "waiting_approval"
    assert (
        c.post(
            base + "/complete",
            json={"result": result | {"text": "different"}},
            headers=target.headers,
        ).status_code
        == 409
    )
    assert c.get(base, headers=sender.headers).json()["result"] == result
    assert c.get(base, headers=stranger.headers).status_code == 404
    # Legacy representations and events never see private execution fields.
    stored = dict(hub.db.fetch_one("SELECT * FROM tasks WHERE id=:id", {"id": tid}))
    for marker in ("PRIVATE-GOAL", "PRIVATE-SNAPSHOT", "PRIVATE-RESULT"):
        assert marker not in canonical(stored)
        for path in ("/v1/tasks/" + tid, "/v1/tasks/"):
            assert marker not in c.get(path, headers=hub.admin).text
    logs = capsys.readouterr().out
    assert (
        "PRIVATE-SNAPSHOT" not in logs
        and "PRIVATE-RESULT" not in logs
        and target.key not in logs
    )
    reviewed = c.get(base, headers=hub.admin).json()
    approved = c.post(
        f"/v1/pi-hub/admin/tasks/{tid}/approve", headers=hub.admin,
        json={"review_sha256": reviewed["review_sha256"]},
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "completed"
    assert c.post(base + "/cancel", headers=sender.headers).status_code == 409


def test_task_idempotency_parallel_and_different_content(hub):
    sender, target = enroll(hub), enroll(hub)
    b = body(target)
    with ThreadPoolExecutor(max_workers=2) as pool:
        tasks = list(
            pool.map(
                lambda _: PiHubService(hub.db).submit(sender.identity, b), range(2)
            )
        )
    assert tasks[0] == tasks[1]
    assert PiHubService(hub.db).submit(sender.identity, b) == tasks[0]
    with pytest.raises(HTTPException) as exc:
        hub.svc.submit(sender.identity, b.model_copy(update={"goal": "changed"}))
    assert exc.value.status_code == 409
    assert hub.db.fetch_one("SELECT COUNT(*) AS n FROM tasks")["n"] == 1


def test_legacy_mutations_and_restarts_cannot_change_pi_task(hub):
    sender, target, stranger, b, task = submitted(hub)
    tid = task["task_id"]
    svc = TaskService(hub.db)
    assert not svc.claim_task(tid, TaskClaim(agent_id=stranger.device["agent_id"]))
    with pytest.raises(ValueError):
        svc.update_task(tid, TaskUpdate(title="hijacked"))
    assert not svc.cancel_task(tid)
    with pytest.raises(ValueError):
        svc.task_repo.delete(tid)
    consent = task["consent_sha256"]
    hub.svc.transition(target.identity, tid, "claim", consent)
    # Even a forged/legacy identity equal to the target cannot bypass consent.
    assert not svc.start_task(tid, target.device["agent_id"])
    assert not svc.fail_task(
        tid, target.device["agent_id"], TaskFail(error_message="bad", retryable=True)
    )
    hub.svc.transition(target.identity, tid, "start", consent)
    assert not svc.complete_task(
        tid, target.device["agent_id"], TaskComplete(result_summary="fake")
    )
    assert svc.drain_tasks() == 0
    hub.db.execute(
        "UPDATE tasks SET lease_until=:past WHERE id=:id",
        {
            "past": (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(),
            "id": tid,
        },
    )
    assert TaskRepository(hub.db).cleanup_expired_leases() == 0
    with pytest.raises(ValueError):
        svc.recover_task(tid, "admin")
    assert hub.svc.get_task(tid, target.identity)["status"] == "running"
    with pytest.raises(HTTPException) as exc:
        PiHubService(hub.db).transition(target.identity, tid, "start", consent)
    assert exc.value.status_code == 409
    assert hub.svc.transition(sender.identity, tid, "cancel")["status"] == "cancelled"


def test_concurrent_claim_only_one_task_and_cancel_rights(hub):
    sender, target, stranger, b, task = submitted(hub)
    other = hub.svc.submit(sender.identity, body(target))

    def claim(task):
        try:
            return PiHubService(hub.db).transition(
                target.identity, task["task_id"], "claim", task["consent_sha256"]
            )["status"]
        except HTTPException as exc:
            return exc.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(claim, [task, other]))
    assert sorted(outcomes, key=str) == [409, "claimed"]
    with pytest.raises(HTTPException) as exc:
        hub.svc.transition(stranger.identity, task["task_id"], "cancel")
    assert exc.value.status_code == 404
    assert (
        hub.svc.transition(sender.identity, task["task_id"], "cancel")["status"]
        == "cancelled"
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("snapshot_sha256", "0" * 64),
        ("goal", "bad\0goal"),
        ("snapshot", "🌍" * 7000),
        ("model", "paid/model"),
        ("profile_revision", "main"),
    ],
)
def test_submission_validation(hub, field, value):
    a, b = enroll(hub), enroll(hub)
    data = body(b).model_dump() | {field: value}
    assert (
        hub.client.post("/v1/pi-hub/tasks", json=data, headers=a.headers).status_code
        == 422
    )
    assert hub.db.fetch_one("SELECT COUNT(*) AS n FROM tasks")["n"] == 0


def test_database_transaction_rolls_back_and_does_not_replay_uncertainty(
    hub, monkeypatch
):
    with pytest.raises(RuntimeError):
        with hub.db.transaction():
            hub.db.execute(
                "INSERT INTO pi_pairings(id,name,origin,challenge,comparison_code,created_at,expires_at,client_hash) VALUES ('x','n','o','c','d',1,2,'h')"
            )
            raise RuntimeError("rollback")
    assert hub.db.fetch_one("SELECT id FROM pi_pairings WHERE id='x'") is None
    conn = hub.db._get_connection()

    class BrokenCommit:
        def execute(self, *a, **k):
            return conn.execute(*a, **k)

        def commit(self):
            raise RuntimeError("stream not found")

        def rollback(self):
            return conn.rollback()

    monkeypatch.setattr(hub.db._local, "connection", BrokenCommit())
    with pytest.raises(RuntimeError):
        with hub.db.transaction():
            hub.db.execute("UPDATE pi_pairings SET status='denied'")
    assert hub.db._local.connection.__class__ is BrokenCommit
    monkeypatch.setattr(hub.db._local, "connection", conn)


def test_git_catalog_immutable_hashes_link_and_path_negatives(
    hub, tmp_path, monkeypatch
):
    repo = tmp_path / "profiles"
    repo.mkdir()
    (repo / "full").mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args]).decode().strip()

    git("init", "-q")
    git("config", "user.email", "test@example.test")
    git("config", "user.name", "Test")
    text = "Reviewed instructions"
    recipe = dict(
        schema=2,
        name="everyday",
        revision="0" * 40,
        settings={"defaultModel": "safe"},
        packages=["npm:test-package@1.2.3"],
        files={
            "APPEND_SYSTEM.md": {
                "text": text,
                "sha256": hashlib.sha256(text.encode()).hexdigest(),
            }
        },
        mcp={},
        local_paths=[],
        sha256="0" * 64,
    )
    recipe["sha256"] = digest({k: v for k, v in recipe.items() if k != "sha256"})
    source = repo / "full/everyday.json"
    source.write_text(canonical(recipe))
    git("add", "full")
    git("commit", "-qm", "reviewed")
    rev = git("rev-parse", "HEAD")
    monkeypatch.setattr(get_settings(), "pi_hub_profile_repo", str(repo))
    d = enroll(hub)
    assert hub.client.get("/v1/pi-hub/profiles").status_code == 401
    listed = hub.client.get("/v1/pi-hub/profiles", headers=d.headers).json()["profiles"]
    assert len(listed) == 1 and listed[0]["revision"] == rev
    result = hub.client.get(
        f"/v1/pi-hub/profiles/everyday/{rev}", headers=d.headers
    ).json()
    assert result["sha256"] == digest(
        {k: v for k, v in result.items() if k != "sha256"}
    )
    source.write_text("not committed")
    assert PiProfileCatalog(str(repo)).manifest("everyday", rev) == result
    source.write_text(
        canonical(
            recipe
            | {
                "files": {
                    "../auth.json": {
                        "text": text,
                        "sha256": hashlib.sha256(text.encode()).hexdigest(),
                    }
                }
            }
        )
    )
    git("add", "full")
    git("commit", "-qm", "invalid path")
    with pytest.raises(HTTPException) as exc:
        PiProfileCatalog(str(repo)).manifest("everyday", git("rev-parse", "HEAD"))
    assert exc.value.status_code == 422
    source.unlink()
    source.symlink_to("../not-profile")
    git("add", "full")
    git("commit", "-qm", "invalid link")
    with pytest.raises(HTTPException) as exc:
        PiProfileCatalog(str(repo)).manifest("everyday", git("rev-parse", "HEAD"))
    assert exc.value.status_code == 404


def test_reviewed_full_seed_schema_and_mcp_secret_boundaries():
    from pathlib import Path
    from app.services.pi_profile_catalog import validate_manifest

    for path in (Path(__file__).parents[1] / "fixtures/pi_profiles").glob("*.json"):
        seed = json.loads(path.read_text())
        assert validate_manifest(seed) == seed
        invalid = seed | {
            "mcp": {
                "mcpServers": {
                    "example": {
                        "command": "node",
                        "inheritEnv": False,
                        "env": {"TOKEN": "literal-secret"},
                    }
                }
            }
        }
        invalid["sha256"] = digest({k: v for k, v in invalid.items() if k != "sha256"})
        with pytest.raises(ValueError):
            validate_manifest(invalid)


def test_fail_never_retries_and_revocation_blocks_active_transitions(hub):
    sender, target, stranger, b, task = submitted(hub)
    tid = task["task_id"]
    consent = task["consent_sha256"]
    hub.svc.transition(target.identity, tid, "claim", consent)
    assert hub.svc.transition(target.identity, tid, "fail")["status"] == "failed"
    assert hub.svc.transition(target.identity, tid, "fail")["status"] == "failed"
    assert hub.svc.tasks.get_task(tid).retry_count == 0
    with pytest.raises(HTTPException):
        hub.svc.transition(target.identity, tid, "claim", consent)
    other = hub.svc.submit(sender.identity, body(target))
    hub.svc.transition(
        target.identity, other["task_id"], "claim", other["consent_sha256"]
    )
    hub.svc.revoke(target.device["device_id"], "admin")
    with pytest.raises(HTTPException) as exc:
        hub.svc.transition(
            target.identity, other["task_id"], "start", other["consent_sha256"]
        )
    assert exc.value.status_code == 401
    with pytest.raises(HTTPException) as exc:
        hub.svc.submit(sender.identity, body(target))
    assert exc.value.status_code == 404


def test_legacy_routes_cannot_mutate_even_with_target_identity(hub):
    sender, target, stranger, b, task = submitted(hub)
    legacy = APIKeyManager(hub.db).create_api_key(
        name="unrelated",
        key_type=APIKeyType.AGENT,
        scopes=["acn:task_submit"],
        metadata={"agent_id": target.device["agent_id"]},
    )
    headers = {"X-API-Key": legacy["api_key"]}
    tid = task["task_id"]
    c = hub.client
    assert c.post(f"/v1/acn/tasks/{tid}/claim", headers=headers).status_code == 400
    hub.svc.transition(target.identity, tid, "claim", task["consent_sha256"])
    for action in ("start", "complete", "fail"):
        assert (
            c.post(f"/v1/acn/tasks/{tid}/{action}", headers=headers).status_code == 400
        )
    assert hub.svc.get_task(tid, target.identity)["status"] == "claimed"
    assert c.get(f"/v1/pi-hub/tasks/{tid}", headers=headers).status_code == 401


def test_private_task_envelope_rolls_back_with_queue_and_result(hub, monkeypatch):
    sender, target, stranger, b, task = submitted(hub)
    real = hub.db.execute

    def fail(query, params=None):
        if query.lstrip().startswith("INSERT INTO pi_task_envelopes"):
            raise RuntimeError("synthetic envelope failure")
        return real(query, params)

    monkeypatch.setattr(hub.db, "execute", fail)
    with pytest.raises(RuntimeError):
        hub.svc.submit(sender.identity, body(target))
    assert hub.db.fetch_one("SELECT COUNT(*) AS n FROM tasks")["n"] == 1
    monkeypatch.setattr(hub.db, "execute", real)
    tid = task["task_id"]
    consent = task["consent_sha256"]
    hub.svc.transition(target.identity, tid, "claim", consent)
    hub.svc.transition(target.identity, tid, "start", consent)
    monkeypatch.setattr(hub.svc.tasks, "complete_task", lambda *a: False)
    with pytest.raises(HTTPException):
        hub.svc.transition(
            target.identity,
            tid,
            "complete",
            result={
                "text": "result",
                "model": b.model,
                "provider": "openrouter",
                "usage": {},
            },
        )
    assert hub.svc.get_task(tid, target.identity)["result"] is None
    assert hub.svc.get_task(tid, target.identity)["status"] == "running"


def test_https_and_explicit_loopback_boundary(hub, monkeypatch):
    with TestClient(hub.client.app, base_url="http://hub.example.test") as insecure:
        assert insecure.get("/v1/pi-hub/info").status_code == 400
        assert (
            insecure.get(
                "/v1/pi-hub/info", headers={"X-Forwarded-Proto": "https"}
            ).status_code
            == 400
        )
    monkeypatch.setattr(get_settings(), "pi_hub_allow_loopback", True)
    with TestClient(
        hub.client.app, base_url="http://127.0.0.1", client=("127.0.0.1", 32123)
    ) as local:
        assert local.get("/v1/pi-hub/info").status_code == 200


def test_device_binding_and_expiry_rechecked_inside_mutation(hub):
    sender, target, stranger, b, task = submitted(hub)
    # A dependency result captured before revocation/scope mutation cannot be
    # used after acquiring the transaction lock to execute an authorized task.
    hub.db.execute(
        "UPDATE api_keys SET scopes='[]' WHERE id=:id",
        {"id": target.identity["key_id"]},
    )
    with pytest.raises(HTTPException) as exc:
        hub.svc.transition(
            target.identity, task["task_id"], "claim", task["consent_sha256"]
        )
    assert exc.value.status_code == 401
    hub.db.execute(
        "UPDATE api_keys SET expires_at=:past WHERE id=:id",
        {
            "id": sender.identity["key_id"],
            "past": (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),
        },
    )
    assert hub.client.get("/v1/pi-hub/me", headers=sender.headers).status_code == 401
    assert (
        next(
            d for d in hub.svc.devices() if d["device_id"] == sender.device["device_id"]
        )["is_active"]
        is False
    )


def test_admin_can_cancel_uncertain_task_but_never_requeue(hub):
    sender, target, stranger, b, task = submitted(hub)
    tid = task["task_id"]
    hub.svc.transition(target.identity, tid, "claim", task["consent_sha256"])
    hub.svc.transition(target.identity, tid, "start", task["consent_sha256"])
    for device in (sender, target):
        hub.svc.revoke(device.device["device_id"], "admin")
    for status in ("queued", "completed", "failed"):
        assert (
            hub.client.patch(
                f"/v1/tasks/{tid}/status", headers=hub.admin, json={"status": status}
            ).status_code
            == 409
        )
    cancelled = hub.client.patch(
        f"/v1/tasks/{tid}/status", headers=hub.admin, json={"status": "cancelled"}
    )
    assert cancelled.status_code == 200
    assert hub.svc.get_task(tid, admin=True)["status"] == "cancelled"
    assert hub.svc.get_task(tid, admin=True)["snapshot"] == b.snapshot
    assert (
        hub.client.patch(
            f"/v1/tasks/{tid}/status", headers=hub.admin, json={"status": "queued"}
        ).status_code
        == 409
    )


def test_fresh_alembic_schema_matches_pi_metadata(tmp_path, monkeypatch):
    from alembic import command
    from alembic.config import Config
    from pathlib import Path
    import sqlite3

    settings = get_settings()
    path = tmp_path / "migrated.sqlite"
    monkeypatch.setattr(settings, "db_path", str(path))
    monkeypatch.setattr(settings, "turso_database_url", None)
    monkeypatch.setattr(settings, "turso_auth_token", None)
    config = Config()
    config.set_main_option(
        "script_location", str(Path(__file__).resolve().parents[2] / "alembic")
    )
    command.upgrade(config, "head")
    command.upgrade(config, "head")
    with sqlite3.connect(path) as db:
        assert (
            db.execute("SELECT version_num FROM alembic_version").fetchone()[0]
            == "0007"
        )
        for table in ("pi_pairings", "pi_devices", "pi_task_envelopes"):
            actual = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
            assert actual == set(Base.metadata.tables[table].columns.keys())
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
