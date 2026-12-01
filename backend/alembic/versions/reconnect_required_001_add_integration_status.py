"""Add reconnect_required to the integration status enum.

Revision ID: reconnect_required_001
Revises: 989d0c2c28f1
Create Date: 2026-12-01

The Python enum persists member names (ACTIVE, ERROR, ...).
reconnect_required is a connection state, not a sync status.
"""

from alembic import op

revision = "reconnect_required_001"
down_revision = "989d0c2c28f1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ADD VALUE cannot run inside a transaction on PostgreSQL before 12.
    with op.get_context().autocommit_block():
        op.execute(
            "ALTER TYPE integrationstatus ADD VALUE IF NOT EXISTS 'RECONNECT_REQUIRED'"
        )


def downgrade() -> None:
    # PostgreSQL cannot drop a single enum label.
    pass
