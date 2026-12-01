"""V2.10: structured rules and linked-offer evidence, no policy activation."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0008_community_policy"
down_revision = "0007_group_requests"
branch_labels = depends_on = None


def upgrade():
    op.add_column("incidents", sa.Column("policy_rule", sa.String(32)))
    op.add_column("incidents", sa.Column("strike_group_id", sa.Uuid()))
    op.create_index(
        "ix_incidents_strike_group",
        "incidents",
        ["chat_id", "user_id", "strike_group_id"],
    )
    op.add_column("checks", sa.Column("policy_rule", sa.String(32)))
    op.add_column(
        "checks",
        sa.Column(
            "evidence", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
    )


def downgrade():
    raise RuntimeError(
        "Keep additive V2.10 evidence when rolling application code back."
    )
