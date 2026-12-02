"""merge upstream v0.13.5 head with fork head

Topology-only merge revision. After syncing upstream v0.13.2 -> v0.13.5
the migration graph forks at the fork's v0.13.2 merge head into:
  - upstream's v0.13.3 - v0.13.5 chain:
        9f6c2a8d1b43 -> c4e1a7d93b20 (terminal grants -> machine)
                      -> b7d4f1a2c960 (resource tags)
                      -> d2f86c0b41ae (folder view state)
                      -> 5e7a2c9d4b13 (chat history -> chat_message rows)
  - the fork's v0.13.2 join node: kb06mergeheads

Both branches are disjoint from the fork's own config-seeding and model
repair revisions, and the fork adds no schema of its own between v0.13.2
and v0.13.5, so the merge order is safe. This join produces a single head
so `alembic upgrade head` resolves cleanly on fresh and existing
databases alike.

Revision ID: kb07mergeheads
Revises: 5e7a2c9d4b13, kb06mergeheads
Create Date: 2026-12-02 12:00:00.000000

"""

from typing import Sequence, Union

revision: str = 'kb07mergeheads'
down_revision: Union[str, None] = ('5e7a2c9d4b13', 'kb06mergeheads')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Topology-only merge: no schema changes. The two parent branches
    # already applied their disjoint migrations; this node just closes
    # the graph so alembic has a single head.
    pass


def downgrade() -> None:
    pass
