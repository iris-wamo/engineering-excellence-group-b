"""task comment author set null on user delete

Revision ID: f2b7c4d8e931
Revises: e7a1c3b9d520
Create Date: 2026-11-30 11:15:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "f2b7c4d8e931"
down_revision: str | None = "e7a1c3b9d520"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint(
        "task_comment_user_id_fkey", "task_comment", type_="foreignkey", if_exists=True
    )
    op.alter_column("task_comment", "user_id", existing_type=sa.Integer(), nullable=True)
    op.create_foreign_key(
        "fk_task_comment_user_id",
        "task_comment",
        "user",
        ["user_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint("fk_task_comment_user_id", "task_comment", type_="foreignkey")
    op.execute("DELETE FROM task_comment WHERE user_id IS NULL")
    op.alter_column("task_comment", "user_id", existing_type=sa.Integer(), nullable=False)
    op.create_foreign_key(
        "task_comment_user_id_fkey",
        "task_comment",
        "user",
        ["user_id"],
        ["id"],
        ondelete="CASCADE",
    )
