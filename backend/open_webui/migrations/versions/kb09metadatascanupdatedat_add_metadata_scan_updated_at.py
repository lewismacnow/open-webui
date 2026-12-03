"""add updated_at to metadata_scan

The scan row needs a "last progress" stamp so a scan whose worker died
(a crash, a container restart) can be recognised as stale. A scan left at
"running" blocks every later scan on the same knowledge base - the API
refuses to start one while another is running - so a stuck row needs to
clear itself.

Existing rows are backfilled from started_at.

Revision ID: kb09metadatascanupdatedat
Revises: kb08metadatascanflags
Create Date: 2026-12-03 11:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = 'kb09metadatascanupdatedat'
down_revision: Union[str, None] = 'kb08metadatascanflags'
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
        return
    if 'updated_at' not in existing:
        with op.batch_alter_table('metadata_scan') as batch_op:
            batch_op.add_column(sa.Column('updated_at', sa.BigInteger(), nullable=True))
    # A running scan that was interrupted keeps its started_at as the best
    # available "last seen" stamp.
    op.execute(sa.text('UPDATE metadata_scan SET updated_at = started_at WHERE updated_at IS NULL'))


def downgrade() -> None:
    existing = _existing_columns('metadata_scan')
    if 'updated_at' not in existing:
        return
    with op.batch_alter_table('metadata_scan') as batch_op:
        batch_op.drop_column('updated_at')
