"""Pi Hub authorization and private envelopes over the existing task service.

No scheduling or model execution happens here. All read/modify/write operations
use one database transaction, including identity/key creation and key revocation.
"""

import hashlib
import json
import secrets
import time
from datetime import datetime, timezone
from uuid import uuid4
from urllib.parse import urlsplit

from fastapi import HTTPException
from ..auth.api_keys import APIKeyManager, APIKeyType
from ..auth.models import AuthenticatedAgent
from ..logging import get_logger
from ..config import get_settings
from ..models.acn import ACNNodeCreate, RemoteAgentRegister
from ..models.pi_hub import canonical, digest
from ..models.tasks import TaskCreate, TaskClaim, TaskComplete, TaskFail
from .remote_agent_service import RemoteAgentService
from .task_service import TaskService

SCOPES = ["pi:device"]
PAIRING_TTL = 600
logger = get_logger(__name__)


def public_origin(settings):
    value = settings.pi_hub_public_origin
    try:
        parsed = urlsplit(value)
        loopback = settings.pi_hub_allow_loopback and parsed.hostname in (
            "localhost",
            "127.0.0.1",
            "::1",
        )
        if (
            not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.path
            or parsed.query
            or parsed.fragment
            or value != f"{parsed.scheme}://{parsed.netloc}"
            or (parsed.scheme != "https" and not (loopback and parsed.scheme == "http"))
            or (parsed.port not in (None, 443) and not loopback)
            or any(c.isspace() for c in value)
            or "\\" in value
        ):
            raise ValueError()
    except ValueError:
        raise HTTPException(
            503, "Configure a valid pinned Pi Hub public origin"
        ) from None
    return value


class PiHubService:
    def __init__(self, database):
        self.db = database
        self.settings = get_settings()
        self.keys = APIKeyManager(database)
        self.tasks = TaskService(database, pi_authorized=True)

    def info(self):
        return dict(
            version=2,
            public_origin=public_origin(self.settings),
            lease_ttl_seconds=self.settings.task_lease_ttl_sec,
            max_snapshot_bytes=24000,
            pairing_ttl_seconds=PAIRING_TTL,
            polling_interval=3,
        )

    def start_pairing(self, data, client):
        origin = public_origin(self.settings)
        if data.origin != origin:
            raise HTTPException(400, "Origin does not match this Pi Hub")
        now = int(time.time())
        client_hash = hashlib.sha256(client.encode()).hexdigest()
        with self.db.transaction():
            counts = self.db.fetch_one(
                """SELECT COUNT(*) AS total,
                SUM(CASE WHEN client_hash = :client THEN 1 ELSE 0 END) AS client_total
                FROM pi_pairings WHERE created_at > :since""",
                {"client": client_hash, "since": now - 600},
            )
            if counts["total"] >= 200 or (counts["client_total"] or 0) >= 20:
                raise HTTPException(429, "Pairing limit reached; wait ten minutes")
            request_id = str(uuid4())
            code = secrets.token_hex(3).upper()
            self.db.execute(
                """INSERT INTO pi_pairings
                (id,name,origin,challenge,comparison_code,created_at,expires_at,client_hash)
                VALUES (:id,:name,:origin,:challenge,:code,:now,:expires,:client)""",
                dict(
                    id=request_id,
                    name=data.name,
                    origin=origin,
                    challenge=data.challenge,
                    code=code,
                    now=now,
                    expires=now + PAIRING_TTL,
                    client=client_hash,
                ),
            )
        return dict(
            request_id=request_id,
            comparison_code=code,
            approval_url=f"{origin}/dashboard/pi-devices?pairing={request_id}",
            expires_at=now + PAIRING_TTL,
            polling_interval=3,
        )

    def _pairing(self, request_id):
        row = self.db.fetch_one(
            "SELECT * FROM pi_pairings WHERE id = :id", {"id": request_id}
        )
        if not row:
            raise HTTPException(404, "Pairing not found")
        p = dict(row)
        if p["status"] in ("pending", "approved") and p["expires_at"] <= time.time():
            self.db.execute(
                "UPDATE pi_pairings SET status = 'expired' WHERE id = :id",
                {"id": request_id},
            )
            p["status"] = "expired"
        return p

    def pairing_details(self, request_id):
        with self.db.transaction():
            p = self._pairing(request_id)
        return dict(
            request_id=p["id"],
            name=p["name"],
            origin=p["origin"],
            comparison_code=p["comparison_code"],
            expires_at=p["expires_at"],
            status=p["status"],
            scopes=SCOPES,
            capabilities=["snapshot:review"],
            device_id=p["device_id"],
        )

    def decide_pairing(self, request_id, decision, admin):
        with self.db.transaction():
            p = self._pairing(request_id)
            if decision == "revoke":
                if p["device_id"]:
                    self._revoke(p["device_id"], admin)
                self.db.execute(
                    "UPDATE pi_pairings SET status='denied', reviewed_by=:admin WHERE id=:id",
                    {"id": request_id, "admin": admin},
                )
                return {"status": "denied"}
            new = "approved" if decision == "approve" else "denied"
            if p["status"] == new:
                return {"status": new}
            if p["status"] != "pending":
                return {"status": p["status"]}
            self.db.execute(
                "UPDATE pi_pairings SET status=:status, reviewed_by=:admin WHERE id=:id",
                {"id": request_id, "status": new, "admin": admin},
            )
            return {"status": new}

    def redeem(self, request_id, verifier):
        invalid = False
        with self.db.transaction():
            p = self._pairing(request_id)
            if p["origin"] != public_origin(self.settings):
                raise HTTPException(409, "Pairing origin changed; connect again")
            if p["attempts"] >= 20:
                raise HTTPException(429, "Pairing locked; request a new pairing")
            if not secrets.compare_digest(
                hashlib.sha256(verifier.encode()).hexdigest(), p["challenge"]
            ):
                self.db.execute(
                    "UPDATE pi_pairings SET attempts=attempts+1 WHERE id=:id",
                    {"id": request_id},
                )
                invalid = True
            elif p["status"] != "approved":
                return {"status": p["status"]}
            else:
                device_id = str(uuid4())
                # Generated internal names avoid both name collisions and identity
                # confusion with legacy agent-name login. User label stays private.
                name = "pi-" + device_id
                registration = RemoteAgentService(self.db)
                node = registration.register_node(
                    ACNNodeCreate(node_name=name, node_url=p["origin"])
                )
                agent = registration.register_remote_agent(
                    RemoteAgentRegister(
                        agent_name=name,
                        node_name=name,
                        capabilities=["pi_snapshot_review"],
                        platform="pi",
                    )
                )
                metadata = dict(agent.metadata or {}, pi_device_id=device_id)
                registration.agent_repo.update(
                    agent.id, {"metadata": canonical(metadata)}
                )
                key = self.keys.create_api_key(
                    name=name,
                    key_type=APIKeyType.PI_DEVICE,
                    scopes=SCOPES,
                    created_by=p["reviewed_by"],
                    metadata=dict(
                        device_id=device_id,
                        agent_id=agent.id,
                        node_id=node.id,
                        origin=p["origin"],
                    ),
                )
                self.db.execute(
                    """INSERT INTO pi_devices(id,name,agent_id,node_id,key_id,created_at)
                    VALUES(:id,:name,:agent,:node,:key,:now)""",
                    dict(
                        id=device_id,
                        name=p["name"],
                        agent=agent.id,
                        node=node.id,
                        key=key["key_id"],
                        now=int(time.time()),
                    ),
                )
                self.db.execute(
                    "UPDATE pi_pairings SET status='consumed', device_id=:device WHERE id=:id",
                    {"id": request_id, "device": device_id},
                )
                device = dict(
                    device_id=device_id,
                    name=p["name"],
                    agent_id=agent.id,
                    node_id=node.id,
                    scopes=SCOPES,
                )
        if invalid:
            raise HTTPException(403, "Invalid pairing verifier")
        # No plaintext credential ever enters the DB, URL, logs, or an exception.
        # A lost response is intentionally irretrievable; admin revokes by pairing.
        return {"status": "connected", "device": device, "api_key": key["api_key"]}

    def device(self, identity):
        row = self.db.fetch_one(
            """SELECT d.*, a.metadata AS agent_metadata,
            k.metadata AS key_metadata, k.scopes AS key_scopes FROM pi_devices d
            JOIN api_keys k ON k.id=d.key_id JOIN agents a ON a.id=d.agent_id
            JOIN remote_agent_mappings m ON m.local_agent_id=d.agent_id AND m.node_id=d.node_id
            JOIN acn_nodes n ON n.id=d.node_id
            WHERE d.id=:id AND d.key_id=:key AND d.is_active=1 AND k.is_active=1
            AND k.key_type='pi_device' AND (k.expires_at IS NULL OR julianday(k.expires_at)>julianday('now'))""",
            {"id": identity.get("device_id"), "key": identity.get("key_id")},
        )
        if (
            not row
            or json.loads(row["agent_metadata"] or "{}").get("pi_device_id")
            != row["id"]
        ):
            raise HTTPException(401, "Device is disconnected or no longer bound")
        stored = json.loads(row["key_metadata"] or "{}")
        expected = {
            "device_id": row["id"],
            "agent_id": row["agent_id"],
            "node_id": row["node_id"],
            "origin": public_origin(self.settings),
        }
        if (
            any(identity.get(k) != v or stored.get(k) != v for k, v in expected.items())
            or json.loads(row["key_scopes"] or "[]") != SCOPES
        ):
            raise HTTPException(401, "Device binding mismatch")
        return dict(
            device_id=row["id"],
            name=row["name"],
            agent_id=row["agent_id"],
            node_id=row["node_id"],
            scopes=SCOPES,
        )

    def devices(self):
        rows = self.db.fetch_all(
            """SELECT d.*, (k.is_active AND (k.expires_at IS NULL OR julianday(k.expires_at)>julianday('now'))) AS key_active FROM pi_devices d
            JOIN api_keys k ON k.id=d.key_id ORDER BY d.created_at DESC LIMIT 500"""
        )
        return [
            {
                "device_id": r["id"],
                "name": r["name"],
                "agent_id": r["agent_id"],
                "node_id": r["node_id"],
                "is_active": bool(r["is_active"] and r["key_active"]),
            }
            for r in rows
        ]

    def _revoke(self, device_id, actor):
        row = self.db.fetch_one(
            "SELECT * FROM pi_devices WHERE id=:id", {"id": device_id}
        )
        if not row:
            raise HTTPException(404, "Device not found")
        key = self.db.fetch_one(
            "SELECT is_active FROM api_keys WHERE id=:id", {"id": row["key_id"]}
        )
        if (
            key
            and key["is_active"]
            and not self.keys.revoke_api_key(row["key_id"], revoked_by=actor)
        ):
            raise HTTPException(503, "Revocation not confirmed; retry deliberately")
        self.db.execute(
            "UPDATE pi_devices SET is_active=0, revoked_by=:actor WHERE id=:id",
            {"id": device_id, "actor": actor},
        )
        self.db.execute(
            "UPDATE agents SET status='offline' WHERE id=:id", {"id": row["agent_id"]}
        )

    def revoke(self, device_id, actor, identity=None):
        with self.db.transaction():
            if identity:
                self.device(identity)
                if identity["device_id"] != device_id:
                    raise HTTPException(403, "Cannot revoke another device")
            self._revoke(device_id, actor)
        return {"revoked": True}

    def _task(self, task_id, identity=None, admin=False):
        row = self.db.fetch_one(
            "SELECT * FROM pi_task_envelopes WHERE task_id=:id", {"id": task_id}
        )
        if not row or (
            not admin and identity["device_id"] not in (row["sender"], row["target"])
        ):
            raise HTTPException(404, "Task not found")
        task = self.tasks.get_task(task_id)
        if not task:
            raise HTTPException(404, "Task not found")
        data = {
            key: row[key]
            for key in (
                "task_id",
                "sender",
                "target",
                "goal",
                "snapshot",
                "snapshot_sha256",
                "model",
                "profile_revision",
                "consent_sha256",
            )
        }
        data.update(
            status=task.status,
            lease_until=task.lease_until.isoformat() if task.lease_until else None,
            result=json.loads(row["result"]) if row["result"] else None,
        )
        # Keep the frozen device DTO unchanged; only admin review adds a proof.
        if admin:
            data["review_sha256"] = (
                digest({
                    k: data[k]
                    for k in ("task_id", "sender", "target", "consent_sha256", "result")
                })
                if data["result"] is not None else None
            )
        return data

    def submit(self, identity, body):
        with self.db.transaction():
            self.device(identity)
            data = body.model_dump()
            content_hash = digest(data)
            found = self.db.fetch_one(
                "SELECT task_id,content_sha256 FROM pi_task_envelopes WHERE sender=:sender AND request_id=:request",
                {"sender": identity["device_id"], "request": body.request_id},
            )
            if found:
                if found["content_sha256"] != content_hash:
                    raise HTTPException(
                        409, "Request ID already bound to different content"
                    )
                return self._task(found["task_id"], identity)
            target = self.db.fetch_one(
                """SELECT d.key_id, k.metadata FROM pi_devices d
                JOIN api_keys k ON k.id=d.key_id WHERE d.id=:id""",
                {"id": body.target},
            )
            if not target:
                raise HTTPException(404, "Target device unavailable")
            try:
                self.device(
                    {**json.loads(target["metadata"]), "key_id": target["key_id"]}
                )
            except HTTPException:
                raise HTTPException(404, "Target device unavailable") from None
            consent = digest(
                dict(
                    sender=identity["device_id"],
                    **{
                        k: data[k]
                        for k in (
                            "target",
                            "goal",
                            "snapshot_sha256",
                            "model",
                            "profile_revision",
                        )
                    },
                )
            )
            task = self.tasks.create_task(
                TaskCreate(
                    title="Pi snapshot review",
                    description="Private Pi Hub analysis",
                    task_type="analysis",
                    required_capabilities=["pi_snapshot_review"],
                    payload={"pi_hub": 2},
                    max_retries=0,
                )
            )
            params = {
                **data,
                "task": task.id,
                "sender": identity["device_id"],
                "hash": content_hash,
                "consent": consent,
            }
            self.db.execute(
                """INSERT INTO pi_task_envelopes
                (task_id,sender,target,request_id,content_sha256,goal,snapshot,snapshot_sha256,model,profile_revision,consent_sha256)
                VALUES(:task,:sender,:target,:request_id,:hash,:goal,:snapshot,:snapshot_sha256,:model,:profile_revision,:consent)""",
                params,
            )
            return self._task(task.id, identity)

    def by_request(self, identity, request_id):
        self.device(identity)
        row = self.db.fetch_one(
            "SELECT task_id FROM pi_task_envelopes WHERE sender=:sender AND request_id=:request",
            {"sender": identity["device_id"], "request": request_id},
        )
        if not row:
            raise HTTPException(404, "Task not found")
        return self._task(row["task_id"], identity)

    def list_tasks(self, identity):
        self.device(identity)
        rows = self.db.fetch_all(
            """SELECT p.task_id FROM pi_task_envelopes p JOIN tasks t ON t.id=p.task_id
            WHERE sender=:id OR target=:id ORDER BY t.created_at DESC LIMIT 100""",
            {"id": identity["device_id"]},
        )
        return [self._task(r["task_id"], identity) for r in rows]

    def get_task(self, task_id, identity=None, admin=False):
        if identity:
            self.device(identity)
        return self._task(task_id, identity, admin)

    def approve_task(self, task_id, review_sha256, admin):
        """Approve only the exact private result the authenticated admin reviewed."""
        if (
            not isinstance(admin, AuthenticatedAgent)
            or admin.role != "admin"
            or not admin.is_active
        ):
            raise HTTPException(403, "Admin review required")
        with self.db.transaction():
            data = self._task(task_id, admin=True)
            if (
                data["status"] != "waiting_approval"
                or data["result"] is None
                or not secrets.compare_digest(review_sha256, data["review_sha256"])
            ):
                raise HTTPException(
                    409, "Pi review changed or is not ready; fetch and review again"
                )
            updated = self.tasks.task_repo.update(
                task_id,
                {"status": "completed", "completed_at": datetime.now(timezone.utc)},
            )
            if not updated:
                raise HTTPException(409, "Pi approval not recorded")
            data = self._task(task_id, admin=True)
        logger.info(
            "pi_task_human_verification", task_id=task_id,
            admin_id=admin.agent_id, review_sha256=review_sha256,
        )
        return data

    def transition(self, identity, task_id, action, consent=None, result=None):
        with self.db.transaction():
            device = self.device(
                identity
            )  # also revalidate after dependency/transaction race
            data = self._task(task_id, identity)
            status = data["status"]
            if action == "cancel":
                if status == "cancelled":
                    return data
                if status in ("completed", "failed", "dead_letter"):
                    raise HTTPException(409, "Task is already terminal")
                success = self.tasks.cancel_task(task_id)
            else:
                if data["target"] != device["device_id"]:
                    raise HTTPException(
                        403, "Only the target device may execute this task"
                    )
                if action in ("claim", "start") and not secrets.compare_digest(
                    consent or "", data["consent_sha256"]
                ):
                    raise HTTPException(409, "Task consent does not match")
                if action == "complete":
                    if result["model"] != data["model"]:
                        raise HTTPException(409, "Result model does not match")
                    if data["result"] is not None:
                        if canonical(result) != canonical(data["result"]):
                            raise HTTPException(
                                409, "A different result is already recorded"
                            )
                        return data
                if action == "fail" and status == "failed":
                    return data
                task = self.tasks.get_task(task_id)
                if action == "claim" and status == "queued":
                    busy = self.db.fetch_one(
                        "SELECT id FROM tasks WHERE owner_agent_id=:agent AND status IN ('claimed','running')",
                        {"agent": device["agent_id"]},
                    )
                    if busy:
                        raise HTTPException(
                            409, "Device has an active or uncertain task"
                        )
                    self.tasks.agent_repo.update(
                        device["agent_id"],
                        {
                            "status": "online",
                            "last_heartbeat": datetime.now(timezone.utc),
                        },
                    )
                    success = self.tasks.claim_task(
                        task_id, TaskClaim(agent_id=device["agent_id"])
                    )
                else:
                    if (
                        task.owner_agent_id != device["agent_id"]
                        or not task.lease_until
                        or task.is_stale()
                    ):
                        raise HTTPException(
                            409, "No valid lease; reconcile without rerunning"
                        )
                    if (action == "claim" and status == "claimed") or (
                        action == "start" and status == "running"
                    ):
                        return data
                    if action == "start" and status == "claimed":
                        success = self.tasks.start_task(task_id, device["agent_id"])
                    elif action == "complete" and status == "running":
                        self.db.execute(
                            "UPDATE pi_task_envelopes SET result=:result WHERE task_id=:id",
                            {"id": task_id, "result": canonical(result)},
                        )
                        # The legacy task row receives only a benign completion marker.
                        success = self.tasks.complete_task(
                            task_id,
                            device["agent_id"],
                            TaskComplete(
                                result_summary="Private Pi Hub result awaiting human verification",
                                output={},
                            ),
                        )
                    elif action == "fail" and status in ("claimed", "running"):
                        success = self.tasks.fail_task(
                            task_id,
                            device["agent_id"],
                            TaskFail(
                                error_message="Pi execution failed; no automatic retry",
                                retryable=False,
                            ),
                        )
                    else:
                        raise HTTPException(409, "Invalid task transition")
            if not success:
                raise HTTPException(409, "Task transition refused")
            return self._task(task_id, identity)
