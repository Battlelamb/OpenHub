"""Real main/middleware regressions: auth precedes the real vector dependency."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException as StarletteHTTPException

from app import middleware
from app.api import routes_search
from app.auth.api_keys import APIKeyManager, APIKeyType
from app.auth.jwt_auth import create_access_token
from app.config import get_settings
from app.database import vector_availability as va
from app.database.connection import get_database
from app.database.repositories.agents import AgentRepository
from app.models.agents import Agent
from app.models.errors import ProblemDetail
from app.services.pi_hub_service import PiHubService
from tests.unit.test_pi_hub import enroll, ORIGIN

PATHS = [
    "/v1/search",
    "/v1/memory/search",
    "/v1/tasks/search",
    "/v1/artifacts/search",
    "/v1/messages/search",
]


@pytest.fixture
def search(test_client, monkeypatch):
    """Real main, lifespan, JWT verification and DB; only external vector IO is fake."""
    settings = get_settings()
    monkeypatch.setattr(settings, "pi_hub_public_origin", ORIGIN)
    db = get_database()
    agent = AgentRepository(db).create(
        Agent(
            agent_name="search-order-" + uuid4().hex, status="online", capabilities=[]
        )
    )
    backend = SimpleNamespace(embed=AsyncMock(return_value=[[0.0]]))
    vector = Mock()
    vector.search_entity.side_effect = lambda kind, *a, **kw: [
        dict(entity_type=kind, id="safe-row", content="synthetic", distance=0.1)
    ]
    vector.list_unindexed.return_value = []
    vector.clear_embedding.return_value = True
    monkeypatch.setattr(routes_search, "get_embedding_service", lambda: backend)
    monkeypatch.setattr(routes_search, "VectorSearchService", lambda _: vector)
    # Spy only: require_vector and is_vector_enabled both run unmodified.
    settings_read = Mock(return_value=settings)
    monkeypatch.setattr(va, "get_settings", settings_read)
    ctx = SimpleNamespace(
        client=test_client,
        settings=settings,
        db=db,
        agent=agent,
        backend=backend,
        vector=vector,
        settings_read=settings_read,
        svc=PiHubService(db),
    )
    yield ctx


def vector_mode(search, monkeypatch, mode):
    monkeypatch.setattr(
        search.settings, "vector_search_enabled", None if mode == "sqlite" else mode
    )
    # Advertise a synthetic configured backend to the real availability predicate.
    # The actual auth DB remains disposable SQLite; no Turso/provider is contacted.
    monkeypatch.setattr(
        va, "get_database", lambda: SimpleNamespace(_use_turso=mode is True)
    )


def headers(search, kind):
    if kind == "anonymous":
        return {}
    if kind == "invalid_jwt":
        return {"Authorization": "Bearer invalid-synthetic-token"}
    if kind == "pi_key":
        return enroll(search).headers
    if kind == "legacy_key":
        key = APIKeyManager(search.db).create_api_key(
            name="search-order", key_type=APIKeyType.READONLY, scopes=["task:read"]
        )
        return {"X-API-Key": key["api_key"]}
    return {
        "Authorization": "Bearer "
        + create_access_token(
            search.agent.id,
            claims={"role": kind, "agent_name": search.agent.agent_name},
        )
    }


def problem(response, expected):
    assert response.status_code == expected, response.text
    assert response.headers["content-type"].split(";")[0] == "application/json"
    body = response.json()
    ProblemDetail.model_validate(body, strict=True)
    assert body["status"] == expected
    assert body["trace_id"] == response.headers["x-request-id"]
    return body


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("kind", ["anonymous", "invalid_jwt", "pi_key", "legacy_key"])
@pytest.mark.parametrize("enabled", [False, True])
def test_search_auth_before_real_vector_check(search, monkeypatch, path, kind, enabled):
    vector_mode(search, monkeypatch, enabled)
    response = search.client.post(
        path, json={"query": "synthetic"}, headers=headers(search, kind)
    )
    problem(response, 401)
    assert response.headers["www-authenticate"] == "Bearer"
    search.settings_read.assert_not_called()
    search.backend.embed.assert_not_called()
    search.vector.search_entity.assert_not_called()


@pytest.mark.parametrize("role", ["agent", "viewer", "admin"])
@pytest.mark.parametrize("mode", [False, "sqlite", True])
def test_authenticated_search_retains_disabled_and_enabled_contract(
    search, monkeypatch, role, mode
):
    vector_mode(search, monkeypatch, mode)
    auth = headers(search, role)
    for path in PATHS:
        response = search.client.post(
            path, json={"query": "synthetic", "top_k": 1}, headers=auth
        )
        if mode is True:
            assert response.status_code == 200, response.text
            assert response.json()["hits"][0]["content"] == "synthetic"
        else:
            body = problem(response, 503)
            assert body["type"] == "https://openhub.dev/problems/vector-unavailable"
            assert body["title"] == "Vector search unavailable"
            assert "Vector search requires Turso" in body["detail"]
            assert body["instance"] == path
    assert search.settings_read.call_count == len(PATHS)
    assert search.backend.embed.await_count == (len(PATHS) if mode is True else 0)


@pytest.mark.parametrize(
    "method,path", [("POST", "/v1/search/reindex"), ("DELETE", "/v1/search/memory/row")]
)
@pytest.mark.parametrize("role", ["anonymous", "agent", "viewer", "admin"])
@pytest.mark.parametrize("enabled", [False, True])
def test_vector_mutations_require_admin_before_availability(
    search, monkeypatch, method, path, role, enabled
):
    vector_mode(search, monkeypatch, enabled)
    response = search.client.request(
        method, path, json={}, headers=headers(search, role)
    )
    expected = (
        401
        if role == "anonymous"
        else 403 if role != "admin" else 200 if enabled else 503
    )
    if expected == 200:
        assert response.status_code == 200, response.text
    else:
        problem(response, expected)
    if role != "admin":
        search.settings_read.assert_not_called()
        search.vector.clear_embedding.assert_not_called()
        search.vector.list_unindexed.assert_not_called()


@pytest.mark.parametrize(
    "detail",
    [
        ["PRIVATE-CREDENTIAL-SENTINEL"],
        {"unexpected": "PRIVATE-CREDENTIAL-SENTINEL"},
        {"title": "Bad", "status": 409, "detail": ["PRIVATE-CREDENTIAL-SENTINEL"]},
        RuntimeError("PRIVATE-CREDENTIAL-SENTINEL"),
    ],
)
def test_non_problem_details_never_stringify_objects_or_leak_logs(monkeypatch, detail):
    log = Mock()
    monkeypatch.setattr(middleware, "logger", log)
    app = FastAPI()
    middleware.setup_error_handlers(app)
    middleware.setup_middleware(app)

    @app.get("/failure")
    def failure():
        raise HTTPException(409, detail=detail)

    with TestClient(app, raise_server_exceptions=False) as client:
        body = problem(client.get("/failure"), 409)
    assert body["detail"] == "Conflict"
    assert "PRIVATE-CREDENTIAL-SENTINEL" not in str(body) + str(log.mock_calls)


@pytest.mark.parametrize("exception", [HTTPException, StarletteHTTPException])
def test_structured_problem_preserves_public_fields_and_headers_not_extensions(
    monkeypatch, exception
):
    log = Mock()
    monkeypatch.setattr(middleware, "logger", log)
    app = FastAPI()
    middleware.setup_error_handlers(app)
    middleware.setup_middleware(app)

    @app.get("/failure")
    def failure():
        raise exception(
            429,
            detail={
                "type": "https://openhub.dev/problems/synthetic",
                "title": "Public title",
                "status": 418,
                "detail": "Safe explanation",
                "errors": [{"field": "query", "message": "Try later"}],
                "instance": "PRIVATE-CREDENTIAL-SENTINEL",
                "trace_id": "forged",
                "internal_exception": RuntimeError("PRIVATE-CREDENTIAL-SENTINEL"),
            },
            headers={"Retry-After": "42", "WWW-Authenticate": "Bearer"},
        )

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/failure")
    body = problem(response, 429)
    assert body["type"] == "https://openhub.dev/problems/synthetic"
    assert body["title"] == "Public title" and body["detail"] == "Safe explanation"
    assert body["errors"] == [{"field": "query", "message": "Try later"}]
    assert body["instance"] == "/failure" and body["trace_id"] != "forged"
    assert response.headers["retry-after"] == "42"
    assert response.headers["www-authenticate"] == "Bearer"
    assert "PRIVATE-CREDENTIAL-SENTINEL" not in str(body) + str(log.mock_calls)


@pytest.mark.parametrize("timing", [False, True])
def test_unexpected_exceptions_do_not_disclose_credentials_even_in_debug(
    monkeypatch, timing
):
    log = Mock()
    monkeypatch.setattr(middleware, "logger", log)
    monkeypatch.setattr(middleware.settings, "debug", True)
    app = FastAPI()
    middleware.setup_error_handlers(app)
    if timing:
        middleware.setup_middleware(app)

    @app.get("/failure")
    def failure():
        raise RuntimeError("PRIVATE-CREDENTIAL-SENTINEL")

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/failure")
    assert response.status_code == 500
    assert response.json()["detail"] == "An unexpected error occurred"
    assert "PRIVATE-CREDENTIAL-SENTINEL" not in response.text + str(log.mock_calls)
