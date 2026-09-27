"""Exercise the installed libSQL REMOTE driver against an offline Hrana fixture.

The fixture implements SQL transport, not Pi logic. Production uses the same
BEGIN/write/read/commit path. No cloud credentials, network provider or fallback.
"""

import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import json
import secrets
import sqlite3
import multiprocessing
import queue
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from app.config import get_settings
from app.database.connection import Database
from app.database.models import Base
from app.models.pi_hub import PairingStart
from app.services.pi_hub_service import PiHubService


@pytest.mark.skipif(
    "fork" not in multiprocessing.get_all_start_methods(),
    reason="Offline Hrana fixture needs POSIX fork",
)
def test_remote_libsql_atomic_pairing_transport(tmp_path, monkeypatch):
    pytest.importorskip("libsql_experimental")
    path = tmp_path / "hrana.sqlite"
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    engine.dispose()
    streams = {}
    statements = []
    events = multiprocessing.get_context("fork").Queue()

    def decode(value):
        kind = value["type"]
        if kind == "null":
            return None
        if kind == "integer":
            return int(value["value"])
        if kind == "float":
            return value["value"]
        if kind == "blob":
            return base64.b64decode(value["base64"])
        return value["value"]

    def encode(value):
        if value is None:
            return {"type": "null"}
        if isinstance(value, int):
            return {"type": "integer", "value": str(value)}
        if isinstance(value, float):
            return {"type": "float", "value": value}
        if isinstance(value, bytes):
            return {"type": "blob", "base64": base64.b64encode(value).decode()}
        return {"type": "text", "value": str(value)}

    def execute(conn, stmt, baton):
        sql = stmt["sql"]
        events.put((baton, sql))
        cur = conn.execute(sql, tuple(decode(v) for v in stmt.get("args", [])))
        cols = [{"name": c[0], "decltype": None} for c in (cur.description or [])]
        rows = [[encode(v) for v in row] for row in cur.fetchall()]
        return {
            "cols": cols,
            "rows": rows,
            "affected_row_count": max(cur.rowcount, 0),
            "last_insert_rowid": str(cur.lastrowid or 0),
            "replication_index": None,
        }

    class Hrana(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            baton = body.get("baton") or str(uuid4())
            if baton not in streams:
                streams[baton] = sqlite3.connect(
                    path, check_same_thread=False, isolation_level=None, timeout=10
                )
            conn = streams[baton]
            results = []
            if "requests" not in body:
                frames = [{"baton": baton, "base_url": None}]
                for i, step in enumerate(body["batch"]["steps"]):
                    result = execute(conn, step["stmt"], baton)
                    frames.append(
                        {"type": "step_begin", "step": i, "cols": result["cols"]}
                    )
                    frames.extend({"type": "row", "row": r} for r in result["rows"])
                    frames.append(
                        {
                            "type": "step_end",
                            "affected_row_count": result["affected_row_count"],
                            "last_insert_rowid": result["last_insert_rowid"],
                        }
                    )
                result = (
                    chr(10).join(json.dumps(f) for f in frames) + chr(10)
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(result)))
                self.end_headers()
                self.wfile.write(result)
                return
            for operation in body["requests"]:
                try:
                    kind = operation["type"]
                    if kind == "close":
                        conn.close()
                        streams.pop(baton, None)
                        baton = None
                        response = {"type": "close"}
                    elif kind == "describe":
                        sql = operation["sql"]
                        params = [{"name": None} for _ in range(sql.count("?"))]
                        cols = []
                        if sql.lstrip().upper().startswith("SELECT"):
                            cur = conn.execute(sql, [None] * len(params))
                            cols = [
                                {"name": c[0], "decltype": None}
                                for c in (cur.description or [])
                            ]
                        response = {
                            "type": "describe",
                            "result": {
                                "params": params,
                                "cols": cols,
                                "is_explain": False,
                                "is_readonly": sql.lstrip()
                                .upper()
                                .startswith("SELECT"),
                            },
                        }
                    elif kind == "get_autocommit":
                        response = {
                            "type": "get_autocommit",
                            "is_autocommit": not conn.in_transaction,
                        }
                    elif kind == "batch":
                        values = []
                        errors = []
                        for step in operation["batch"]["steps"]:
                            assert (
                                step.get("condition") is None
                            ), "unsupported condition"
                            try:
                                values.append(execute(conn, step["stmt"], baton))
                                errors.append(None)
                            except Exception as exc:
                                values.append(None)
                                errors.append(
                                    {"message": str(exc), "code": "SQLITE_ERROR"}
                                )
                        response = {
                            "type": "batch",
                            "result": {
                                "step_results": values,
                                "step_errors": errors,
                                "replication_index": None,
                            },
                        }
                    else:
                        assert kind == "execute", kind
                        response = {
                            "type": "execute",
                            "result": execute(conn, operation["stmt"], baton),
                        }
                    results.append({"type": "ok", "response": response})
                except Exception as exc:
                    results.append(
                        {
                            "type": "error",
                            "error": {"message": str(exc), "code": "SQLITE_ERROR"},
                        }
                    )
            result = json.dumps(
                {"baton": baton, "base_url": None, "results": results}
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(result)))
            self.end_headers()
            self.wfile.write(result)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Hrana)
    process = multiprocessing.get_context("fork").Process(
        target=server.serve_forever, daemon=True
    )
    process.start()
    db = Database(str(path))
    db._use_turso = True
    db._turso_url = f"http://127.0.0.1:{server.server_port}"
    db._turso_token = "offline-synthetic"
    monkeypatch.setattr(
        get_settings(), "pi_hub_public_origin", "https://hub.example.test"
    )
    try:
        svc = PiHubService(db)
        verifier = secrets.token_urlsafe(32)
        p = svc.start_pairing(
            PairingStart(
                name="Remote driver",
                origin="https://hub.example.test",
                challenge=hashlib.sha256(verifier.encode()).hexdigest(),
            ),
            "offline-client",
        )
        svc.decide_pairing(p["request_id"], "approve", "admin")
        replies = [PiHubService(db).redeem(p["request_id"], verifier) for _ in range(2)]
        while True:
            try:
                statements.append(events.get(timeout=0.2))
            except queue.Empty:
                break
        assert sorted(r["status"] for r in replies) == ["connected", "consumed"]
        assert db.fetch_one("SELECT COUNT(*) AS n FROM pi_devices")["n"] == 1
        # All identity/key/consume statements must share ONE committed remote
        # stream transaction, with no hidden per-statement commit in between.
        by_stream = {}
        for stream, sql in statements:
            by_stream.setdefault(stream, []).append(sql.strip().rstrip(";").upper())
        committed_pairings = 0
        for sqls in by_stream.values():
            transaction = []
            for sql in sqls:
                if sql == "BEGIN IMMEDIATE":
                    transaction = []
                elif sql == "COMMIT":
                    if any("INSERT INTO API_KEYS" in item for item in transaction):
                        for table in (
                            "ACN_NODES",
                            "AGENTS",
                            "REMOTE_AGENT_MAPPINGS",
                            "PI_DEVICES",
                        ):
                            assert any(
                                "INSERT INTO " + table in item for item in transaction
                            )
                        assert any(
                            "CONSUMED" in item and "UPDATE PI_PAIRINGS" in item
                            for item in transaction
                        )
                        committed_pairings += 1
                    transaction = []
                else:
                    transaction.append(sql)
        assert committed_pairings == 1
        real = svc.keys.create_api_key

        def broken(**kwargs):
            real(**kwargs)
            raise RuntimeError("synthetic post-key failure")

        p2 = svc.start_pairing(
            PairingStart(
                name="Rollback",
                origin="https://hub.example.test",
                challenge=hashlib.sha256(verifier.encode()).hexdigest(),
            ),
            "offline-client",
        )
        svc.decide_pairing(p2["request_id"], "approve", "admin")
        monkeypatch.setattr(svc.keys, "create_api_key", broken)
        with pytest.raises(RuntimeError):
            svc.redeem(p2["request_id"], verifier)
        for table in (
            "agents",
            "api_keys",
            "pi_devices",
            "acn_nodes",
            "remote_agent_mappings",
        ):
            assert db.fetch_one(f"SELECT COUNT(*) AS n FROM {table}")["n"] == 1
        assert svc.pairing_details(p2["request_id"])["status"] == "approved"
    finally:
        db.close_all_connections()
        process.terminate()
        process.join(timeout=5)
        server.server_close()
        events.close()
        for conn in streams.values():
            conn.close()
