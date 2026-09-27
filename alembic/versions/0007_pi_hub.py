"""Persistent Pi pairing, device bindings and private snapshot envelopes.

Revision ID: 0007
Revises: 0006
"""

from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""CREATE TABLE pi_pairings (
        id TEXT PRIMARY KEY, name TEXT NOT NULL, origin TEXT NOT NULL,
        challenge TEXT NOT NULL, comparison_code TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending', created_at INTEGER NOT NULL,
        expires_at INTEGER NOT NULL, client_hash TEXT NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0, reviewed_by TEXT, device_id TEXT
    )""")
    op.execute(
        "CREATE INDEX idx_pi_pairings_rate ON pi_pairings(client_hash, created_at)"
    )
    op.execute("""CREATE TABLE pi_devices (
        id TEXT PRIMARY KEY, name TEXT NOT NULL, agent_id TEXT NOT NULL UNIQUE,
        node_id TEXT NOT NULL UNIQUE, key_id TEXT NOT NULL UNIQUE,
        is_active BOOLEAN NOT NULL DEFAULT 1, created_at INTEGER NOT NULL,
        revoked_by TEXT,
        FOREIGN KEY(agent_id) REFERENCES agents(id),
        FOREIGN KEY(node_id) REFERENCES acn_nodes(id),
        FOREIGN KEY(key_id) REFERENCES api_keys(id)
    )""")
    op.execute("""CREATE TABLE pi_task_envelopes (
        task_id TEXT PRIMARY KEY, sender TEXT NOT NULL, target TEXT NOT NULL,
        request_id TEXT NOT NULL, content_sha256 TEXT NOT NULL,
        goal TEXT NOT NULL, snapshot TEXT NOT NULL, snapshot_sha256 TEXT NOT NULL,
        model TEXT NOT NULL, profile_revision TEXT NOT NULL,
        consent_sha256 TEXT NOT NULL, result TEXT,
        UNIQUE(sender, request_id),
        FOREIGN KEY(task_id) REFERENCES tasks(id),
        FOREIGN KEY(sender) REFERENCES pi_devices(id),
        FOREIGN KEY(target) REFERENCES pi_devices(id)
    )""")
    op.execute("CREATE INDEX idx_pi_task_target ON pi_task_envelopes(target)")


def downgrade():
    op.execute("DROP TABLE pi_task_envelopes")
    op.execute("DROP TABLE pi_devices")
    op.execute("DROP TABLE pi_pairings")
