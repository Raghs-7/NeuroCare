"""Transactional outbox, per-channel opt-in claims and final-turn deduplication."""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"


def upgrade() -> None:
    op.add_column("clinical_records", sa.Column("turn_key", sa.LargeBinary(), nullable=True))
    op.create_table(
        "outbox",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("work_ref", sa.Uuid(), nullable=False, unique=True),
        sa.Column("kind", sa.String(48), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("report_id", sa.Uuid(), sa.ForeignKey("clinical_records.id", ondelete="CASCADE")),
        sa.Column("channel", sa.String(16)),
        sa.UniqueConstraint("report_id", "channel", name="one_notice_per_channel"),
        sa.CheckConstraint(
            "(kind = 'notices.requested.v1' AND report_id IS NOT NULL AND channel IS NOT NULL "
            "AND channel IN ('email','whatsapp')) OR "
            "(kind IN ('reports.queue_changed.v1','appointments.changed.v1') "
            "AND report_id IS NULL AND channel IS NULL)",
            name="outbox_work_scope",
        ),
    )
    op.create_index("ix_outbox_ready", "outbox", ["status", "available_at"])
    op.create_index("ix_outbox_created_at", "outbox", ["created_at"])


def downgrade() -> None:
    op.drop_table("outbox")
    op.drop_column("clinical_records", "turn_key")
