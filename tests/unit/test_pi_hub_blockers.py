"""Regression proof for the three parent-reproduced legacy Pi Hub blockers."""

import asyncio
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from app.api import routes_search, routes_memory, routes_artifacts, routes_messaging
from app.auth.api_keys import APIKeyManager, APIKeyType
from app.auth.jwt_auth import create_access_token
from app.auth.models import AuthenticatedAgent
from app.database.vector_availability import require_vector
from app.models.agents import Agent
from app.models.pi_hub import canonical, digest
from app.models.tasks import TaskCreate, TaskClaim
from app.models.vector_search import SearchRequest
from app.services.capability_matcher import CapabilityMatcher
from app.services.task_service import TaskService
from tests.unit.test_pi_hub import hub, enroll, body, submitted  # noqa: F401

SEARCH_PATHS = [
    "/v1/search",
    "/v1/memory/search",
    "/v1/tasks/search",
    "/v1/artifacts/search",
    "/v1/messages/search",
]


def principal(role="admin", agent_id="review-admin"):
    return AuthenticatedAgent(
        agent_id=agent_id,
        agent_name=agent_id,
        role=role,
        permissions=[],
        is_active=True,
        last_seen=None,
    )


def legacy_agent(hub, caps=None):
    return hub.svc.tasks.agent_repo.create(
        Agent(
            agent_name="ordinary-agent",
            capabilities=caps or ["ordinary"],
            status="online",
        )
    )


def jwt_headers(agent, role="agent"):
    return {
        "Authorization": "Bearer "
        + create_access_token(
            agent.id,
            claims={"role": role, "agent_name": agent.agent_name},
        )
    }


@pytest.fixture
def search(hub, monkeypatch):
    for module in (routes_memory, routes_artifacts, routes_messaging):
        hub.client.app.include_router(module.router)
    hub.client.app.dependency_overrides[require_vector] = lambda: None
    monkeypatch.setattr(routes_search, "get_database", lambda: hub.db)
    backend = SimpleNamespace(embed=AsyncMock(return_value=[[0.0]]))
    service = MagicMock()
    service.search_entity.return_value = [
        dict(
            entity_type="memory",
            id="private-row",
            content="LEGACY-PRIVATE-CONTENT",
            distance=0.0,
        )
    ]
    monkeypatch.setattr(routes_search, "get_embedding_service", lambda: backend)
    monkeypatch.setattr(routes_search, "VectorSearchService", lambda _: service)
    return backend, service


@pytest.mark.parametrize("path", SEARCH_PATHS)
@pytest.mark.parametrize("kind", ["anonymous", "pi_key", "legacy_key", "invalid_jwt"])
def test_search_denies_untrusted_callers_before_embedding(hub, search, path, kind):
    headers = {}
    if kind == "pi_key":
        headers = enroll(hub).headers
    elif kind == "legacy_key":
        key = APIKeyManager(hub.db).create_api_key(
            name="legacy",
            key_type=APIKeyType.READONLY,
            scopes=["task:read"],
        )
        headers = {"X-API-Key": key["api_key"]}
    elif kind == "invalid_jwt":
        headers = {"Authorization": "Bearer invalid"}
    response = hub.client.post(path, headers=headers, json={"query": "private"})
    assert response.status_code in (401, 403), response.text
    assert "LEGACY-PRIVATE-CONTENT" not in response.text
    search[0].embed.assert_not_called()
    search[1].search_entity.assert_not_called()


@pytest.mark.parametrize("role", ["agent", "viewer", "admin"])
def test_search_preserves_existing_authenticated_roles(hub, search, role):
    headers = jwt_headers(legacy_agent(hub), role)
    for path in SEARCH_PATHS:
        response = hub.client.post(path, headers=headers, json={"query": "private"})
        assert response.status_code == 200, response.text
        assert response.json()["hits"][0]["content"] == "LEGACY-PRIVATE-CONTENT"


def test_search_shared_helper_refuses_missing_or_paired_principal(hub, search):
    d = enroll(hub)
    for p in (
        None,
        principal("pi_device", d.device["agent_id"]),
        principal("agent", d.device["agent_id"]),
    ):
        with pytest.raises(HTTPException):
            asyncio.run(routes_search.unified_search(SearchRequest(query="private"), p))
    search[0].embed.assert_not_called()


def waiting(hub):
    sender, target, stranger, b, task = submitted(hub)
    tid, consent = task["task_id"], task["consent_sha256"]
    hub.svc.transition(target.identity, tid, "claim", consent)
    hub.svc.transition(target.identity, tid, "start", consent)
    hub.svc.transition(
        target.identity,
        tid,
        "complete",
        result=dict(
            text="exact reviewed result",
            usage={"output": 4},
            model=b.model,
            provider="openrouter",
        ),
    )
    return tid, sender, target


@pytest.mark.parametrize("boundary", ["service", "api"])
@pytest.mark.parametrize("status", ["completed", "failed"])
def test_generic_pi_approval_is_refused(hub, boundary, status):
    tid, _, _ = waiting(hub)
    if boundary == "service":
        with pytest.raises(ValueError, match="review"):
            TaskService(hub.db).admin_transition_status(tid, status, "admin")
    else:
        response = hub.client.patch(
            f"/v1/tasks/{tid}/status", headers=hub.admin, json={"status": status}
        )
        assert response.status_code == 409, response.text
    task = hub.svc.tasks.get_task(tid)
    assert task.status == "waiting_approval" and task.completed_at is None


def test_pi_review_requires_admin_exact_hash_and_keeps_safe_generic_cancel(hub):
    tid, sender, target = waiting(hub)
    path = f"/v1/pi-hub/admin/tasks/{tid}/approve"
    reviewed = hub.client.get(f"/v1/pi-hub/tasks/{tid}", headers=hub.admin).json()
    expected = digest(
        {
            k: reviewed[k]
            for k in ("task_id", "sender", "target", "consent_sha256", "result")
        }
    )
    assert reviewed["review_sha256"] == expected
    for headers in ({}, sender.headers, target.headers, jwt_headers(legacy_agent(hub))):
        assert hub.client.post(
            path, headers=headers, json={"review_sha256": expected}
        ).status_code in (401, 403)
    assert hub.client.post(path, headers=hub.admin, json={}).status_code == 422
    assert (
        hub.client.post(
            path, headers=hub.admin, json={"review_sha256": "0" * 64}
        ).status_code
        == 409
    )
    with pytest.raises(HTTPException) as exc:
        hub.svc.approve_task(tid, expected, principal("agent"))
    assert exc.value.status_code == 403
    approved = hub.client.post(
        path, headers=hub.admin, json={"review_sha256": expected}
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "completed"
    assert hub.svc.tasks.get_task(tid).completed_at is not None
    assert (
        hub.client.patch(
            f"/v1/tasks/{tid}/status", headers=hub.admin, json={"status": "cancelled"}
        ).status_code
        == 409
    )
    # A different waiting Pi task is still cancellable by admin only.
    task = hub.svc.submit(sender.identity, body(target))
    tid = task["task_id"]
    assert (
        hub.client.patch(
            f"/v1/tasks/{tid}/status",
            headers=sender.headers,
            json={"status": "cancelled"},
        ).status_code
        == 401
    )
    assert (
        hub.client.patch(
            f"/v1/tasks/{tid}/status", headers=hub.admin, json={"status": "cancelled"}
        ).status_code
        == 200
    )


@pytest.mark.parametrize(
    "change", ["result", "identity", "target", "cancel", "missing_result"]
)
def test_pi_review_rechecks_hash_and_state_after_writer_lock(hub, monkeypatch, change):
    tid, _, _ = waiting(hub)
    reviewed = hub.svc.get_task(tid, admin=True)
    proof = reviewed["review_sha256"]
    transaction = hub.db.transaction

    @contextmanager
    def racing_transaction():
        # Model a writer committing just before our transaction acquires its lock.
        if change == "result":
            result = reviewed["result"] | {"usage": {"output": 99}}
            hub.db.execute(
                "UPDATE pi_task_envelopes SET result=:result WHERE task_id=:id",
                {"result": canonical(result), "id": tid},
            )
        elif change == "identity":
            hub.db.execute(
                "UPDATE pi_task_envelopes SET consent_sha256=:hash WHERE task_id=:id",
                {"hash": "f" * 64, "id": tid},
            )
        elif change == "target":
            hub.db.execute(
                "UPDATE pi_task_envelopes SET target=sender WHERE task_id=:id",
                {"id": tid},
            )
        elif change == "missing_result":
            hub.db.execute(
                "UPDATE pi_task_envelopes SET result=NULL WHERE task_id=:id",
                {"id": tid},
            )
        else:
            hub.db.execute(
                "UPDATE tasks SET status='cancelled' WHERE id=:id", {"id": tid}
            )
        with transaction():
            yield

    monkeypatch.setattr(hub.db, "transaction", racing_transaction)
    with pytest.raises(HTTPException) as exc:
        hub.svc.approve_task(tid, proof, principal())
    assert exc.value.status_code == 409
    assert hub.svc.tasks.get_task(tid).status != "completed"


def test_pi_review_cannot_replay_hash_on_an_identical_other_task(hub):
    tid, sender, target = waiting(hub)
    reviewed = hub.svc.get_task(tid, admin=True)
    task = hub.svc.submit(sender.identity, body(target))
    other = task["task_id"]
    for action in ("claim", "start"):
        hub.svc.transition(target.identity, other, action, task["consent_sha256"])
    hub.svc.transition(target.identity, other, "complete", result=reviewed["result"])
    assert task["consent_sha256"] == reviewed["consent_sha256"]
    with pytest.raises(HTTPException) as exc:
        hub.svc.approve_task(other, reviewed["review_sha256"], principal())
    assert exc.value.status_code == 409
    assert hub.svc.tasks.get_task(other).status == "waiting_approval"


def test_review_proof_preserves_frozen_participant_task_shape(hub):
    tid, sender, target = waiting(hub)
    expected = {
        "task_id",
        "status",
        "sender",
        "target",
        "goal",
        "snapshot",
        "snapshot_sha256",
        "model",
        "profile_revision",
        "consent_sha256",
        "lease_until",
        "result",
    }
    for device in (sender, target):
        assert set(hub.svc.get_task(tid, device.identity)) == expected
        assert set(hub.svc.list_tasks(device.identity)[0]) == expected
    reviewed = hub.client.get(f"/v1/pi-hub/tasks/{tid}", headers=hub.admin).json()
    assert set(reviewed) == expected | {"review_sha256"}


def test_pi_review_concurrent_approval_has_only_one_winner(hub):
    tid, _, _ = waiting(hub)
    proof = hub.svc.get_task(tid, admin=True)["review_sha256"]

    def approve(_):
        try:
            return hub.svc.approve_task(tid, proof, principal())["status"]
        except HTTPException as exc:
            return exc.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(approve, range(2)))
    assert sorted(results, key=str) == [409, "completed"]


def test_pi_review_commit_failure_never_reports_success(hub, monkeypatch):
    tid, _, _ = waiting(hub)
    proof = hub.svc.get_task(tid, admin=True)["review_sha256"]
    transaction = hub.db.transaction

    @contextmanager
    def failed_commit():
        with transaction():
            yield
            raise RuntimeError("synthetic failed commit")

    monkeypatch.setattr(hub.db, "transaction", failed_commit)
    with pytest.raises(RuntimeError):
        hub.svc.approve_task(tid, proof, principal())
    assert hub.svc.tasks.get_task(tid).status == "waiting_approval"
    assert hub.svc.tasks.get_task(tid).completed_at is None


def test_legacy_auto_assignment_does_not_hide_work_on_paired_device(hub):
    d = enroll(hub)
    svc = TaskService(hub.db)
    task = svc.create_task(
        TaskCreate(
            title="Legacy review",
            description="Not a Pi envelope",
            required_capabilities=["pi_snapshot_review"],
        )
    )
    stored = svc.get_task(task.id)
    assert stored.status == "queued" and stored.owner_agent_id is None
    agent = svc.agent_repo.get_by_id(d.device["agent_id"])
    assert agent.status == "online" and agent.current_task is None
    assert hub.svc.list_tasks(d.identity) == []


def test_matcher_excludes_paired_identity_not_just_capability(hub):
    d = enroll(hub)
    svc = TaskService(hub.db)
    # Identity is authoritative even if metadata/capabilities change.
    svc.agent_repo.update(
        d.device["agent_id"],
        {"metadata": "{}", "capabilities": canonical(["ordinary"])},
    )
    matcher = CapabilityMatcher(hub.db)
    assert matcher.find_best_agent(["ordinary"]) is None
    assert matcher.find_all_matching_agents(["ordinary"]) == []


@pytest.mark.parametrize("boundary", ["service", "acn", "jwt"])
def test_legacy_explicit_claim_refuses_pi_identity(hub, boundary):
    d = enroll(hub)
    svc = TaskService(hub.db)
    task = svc.create_task(
        TaskCreate(
            title="Legacy task",
            description="Explicit claim",
            required_capabilities=["unmatched"],
        )
    )
    if boundary == "service":
        assert not svc.claim_task(task.id, TaskClaim(agent_id=d.device["agent_id"]))
    elif boundary == "acn":
        key = APIKeyManager(hub.db).create_api_key(
            name="legacy",
            key_type=APIKeyType.AGENT,
            scopes=["acn:task_submit"],
            metadata={"agent_id": d.device["agent_id"]},
        )
        assert (
            hub.client.post(
                f"/v1/acn/tasks/{task.id}/claim", headers={"X-API-Key": key["api_key"]}
            ).status_code
            == 400
        )
    else:
        assert (
            hub.client.post(
                f"/v1/tasks/{task.id}/claim",
                headers=jwt_headers(svc.agent_repo.get_by_id(d.device["agent_id"])),
            ).status_code
            == 400
        )
    assert svc.get_task(task.id).owner_agent_id is None
    assert svc.agent_repo.get_by_id(d.device["agent_id"]).current_task is None


def test_pi_tasks_never_enter_legacy_matching_but_ordinary_tasks_still_do(hub):
    _, _, _, _, task = submitted(hub)
    svc = TaskService(hub.db)
    agent = legacy_agent(hub, ["pi_snapshot_review", "ordinary"])
    pi_task = svc.get_task(task["task_id"])
    assert svc.get_available_tasks(agent.id) == []
    matcher = MagicMock()
    svc.capability_matcher = matcher
    svc._attempt_auto_assignment(pi_task)
    matcher.find_best_agent.assert_not_called()
    # Both normal auto assignment and explicit claims retain their contract.
    svc = TaskService(hub.db)
    ordinary = svc.create_task(
        TaskCreate(
            title="Ordinary task",
            description="Normal auto assignment",
            required_capabilities=["ordinary"],
        )
    )
    assert svc.get_task(ordinary.id).owner_agent_id == agent.id
