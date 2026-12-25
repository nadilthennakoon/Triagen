"""Widen GitHub IDs to match their ORM column types.

Revision ID: 0002_widen_github_ids
Revises: 0001_initial_schema
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0002_widen_github_ids"
down_revision: str = "0001_initial_schema"
branch_labels = None
depends_on = None

GITHUB_ID_COLUMNS = (
    ("repositories", "github_repo_id", False),
    ("pull_requests", "github_pr_id", False),
    ("reviews", "github_review_id", True),
)


def upgrade() -> None:
    for table, column, nullable in GITHUB_ID_COLUMNS:
        op.alter_column(
            table,
            column,
            existing_type=sa.Integer(),
            type_=sa.BigInteger(),
            existing_nullable=nullable,
        )


def downgrade() -> None:
    for table, column, nullable in reversed(GITHUB_ID_COLUMNS):
        op.alter_column(
            table,
            column,
            existing_type=sa.BigInteger(),
            type_=sa.Integer(),
            existing_nullable=nullable,
        )
