"""add the missing flags to metadata_scan

The fork's enrichment feature added five flags to the ``metadata_scan``
model (``improve_content``, ``update_titles``, ``ignore_low_value``,
``force``, ``include_ignored``) but never added a migration for them.
Every other column of the table has one; these five did not, so on any
database created by migrations the column was missing and the first
query that selected it failed:

    sqlalchemy.exc.ProgrammingError: (psycopg.errors.UndefinedColumn)
    column metadata_scan.improve_content does not exist

which broke ``POST /api/v1/metadata-suggestions/scan`` outright. A
database created from the model (rather than by migrations) happened to
have the columns, which is why it went unnoticed.

This adds them, guarded so it is a no-op where they already exist.

Revision ID: kb08metadatascanflags
Revises: kb07mergeheads
Create Date: 2026-12-03 10:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = 'kb08metadatascanflags'
down_revision: Union[str, None] = 'kb07mergeheads'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _existing_columns(table: str) -> set:
    inspector = sa.inspect(op.get_bind())
    if table not in set(inspector.get_table_names()):
        return set()
    return {c['name'] for c in inspector.get_columns(table)}


def upgrade() -> None:
    existing = _existing_columns('metadata_scan')
    if not existing:
        # The table itself is created by the fork's enrichment migration; a
        # database without it has nothing to fix here.
        return
    with op.batch_alter_table('metadata_scan') as batch_op:
        if 'improve_content' not in existing:
            batch_op.add_column(sa.Column('improve_content', sa.Boolean(), nullable=False, server_default=sa.true()))
        if 'update_titles' not in existing:
            batch_op.add_column(sa.Column('update_titles', sa.Boolean(), nullable=False, server_default=sa.true()))
        if 'ignore_low_value' not in existing:
            batch_op.add_column(sa.Column('ignore_low_value', sa.Boolean(), nullable=False, server_default=sa.true()))
        if 'force' not in existing:
            batch_op.add_column(sa.Column('force', sa.Boolean(), nullable=False, server_default=sa.false()))
        if 'include_ignored' not in existing:
            batch_op.add_column(sa.Column('include_ignored', sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    existing = _existing_columns('metadata_scan')
    if not existing:
        return
    with op.batch_alter_table('metadata_scan') as batch_op:
        if 'include_ignored' in existing:
            batch_op.drop_column('include_ignored')
        if 'force' in existing:
            batch_op.drop_column('force')
        if 'ignore_low_value' in existing:
            batch_op.drop_column('ignore_low_value')
        if 'update_titles' in existing:
            batch_op.drop_column('update_titles')
        if 'improve_content' in existing:
            batch_op.drop_column('improve_content')
