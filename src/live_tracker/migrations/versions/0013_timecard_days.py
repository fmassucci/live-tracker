"""timecard days: what came of each day's timecard, saved in a folder and emailed by itself

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-09 14:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0013'
down_revision: Union[str, Sequence[str], None] = '0012'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table('timecard_days',
    sa.Column('day', sa.Date(), nullable=False),
    sa.Column('people', sa.Integer(), nullable=False),
    sa.Column('file_state', sa.String(length=10), nullable=False),
    sa.Column('file_at', sa.DateTime(), nullable=True),
    sa.Column('file_path', sa.String(length=500), nullable=False),
    sa.Column('file_problem', sa.String(length=20), nullable=False),
    sa.Column('file_detail', sa.String(length=300), nullable=False),
    sa.Column('mail_state', sa.String(length=10), nullable=False),
    sa.Column('mail_at', sa.DateTime(), nullable=True),
    sa.Column('mail_to', sa.String(length=500), nullable=False),
    sa.Column('mail_problem', sa.String(length=20), nullable=False),
    sa.Column('mail_detail', sa.String(length=300), nullable=False),
    sa.Column('tries', sa.Integer(), nullable=False),
    sa.Column('tried_at', sa.DateTime(), nullable=True),
    sa.Column('retry_at', sa.DateTime(), nullable=True),
    sa.PrimaryKeyConstraint('day')
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table('timecard_days')
