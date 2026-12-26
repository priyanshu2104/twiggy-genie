"""nullable budget and reconfirmation

Revision ID: f5638095b53b
Revises: 01342b5906fd
Create Date: 2026-12-26 21:09:14.442414

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f5638095b53b'
down_revision: Union[str, Sequence[str], None] = '01342b5906fd'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('order_confirmations', sa.Column('is_reconfirmation', sa.Boolean(), server_default='false', nullable=False))
    op.add_column('order_confirmations', sa.Column('parent_confirmation_id', sa.Text(), nullable=True))
    op.create_foreign_key(
        'fk_order_confirmations_parent',
        'order_confirmations', 'order_confirmations',
        ['parent_confirmation_id'], ['id'],
    )
    op.drop_constraint('ck_profiles_budget_positive', 'profiles', type_='check')
    op.alter_column('profiles', 'budget', existing_type=sa.INTEGER(), nullable=True)
    op.create_check_constraint('ck_profiles_budget_positive', 'profiles', 'budget IS NULL OR budget > 0')


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint('ck_profiles_budget_positive', 'profiles', type_='check')
    op.execute("UPDATE profiles SET budget = 500 WHERE budget IS NULL")
    op.alter_column('profiles', 'budget', existing_type=sa.INTEGER(), nullable=False)
    op.create_check_constraint('ck_profiles_budget_positive', 'profiles', 'budget > 0')
    op.drop_constraint('fk_order_confirmations_parent', 'order_confirmations', type_='foreignkey')
    op.drop_column('order_confirmations', 'parent_confirmation_id')
    op.drop_column('order_confirmations', 'is_reconfirmation')
