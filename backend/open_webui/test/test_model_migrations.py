"""Every column a model declares must exist in some migration.

A column added to a SQLAlchemy model without a matching migration exists
only on a database created from the model. On a database created by
migrations it is missing, and the first query that selects it fails with
``column ... does not exist`` — which is how the fork's metadata
enrichment flags (five ``metadata_scan`` columns) broke
``POST /api/v1/metadata-suggestions/scan`` on a migrated database.

The check: for every table a model declares, every column it declares
must be mentioned (``sa.Column('name'``) in a migration that also
mentions that table. Coarse on purpose — a migration that touches
several tables contributes all of their columns — but it catches the
real failure: a column nobody ever wrote down.
"""

import ast
import pathlib
import re

import pytest

BACKEND = pathlib.Path(__file__).resolve().parents[2]
MODELS = BACKEND / 'open_webui/models'
MIGRATIONS = BACKEND / 'open_webui/migrations/versions'


def _model_tables() -> dict:
    """table -> set(columns declared on the models)."""
    tables: dict = {}
    for path in sorted(MODELS.rglob('*.py')):
        try:
            tree = ast.parse(path.read_text())
        except SyntaxError:  # pragma: no cover
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            table = None
            columns = set()
            for stmt in node.body:
                if isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Constant):
                    if any(isinstance(t, ast.Name) and t.id == '__tablename__' for t in stmt.targets):
                        table = stmt.value.value
                if isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Call):
                    func_name = getattr(stmt.value.func, 'attr', None) or getattr(stmt.value.func, 'id', None)
                    if func_name in ('Column', 'mapped_column'):
                        for t in stmt.targets:
                            if isinstance(t, ast.Name):
                                columns.add(t.id)
                            elif isinstance(t, ast.AnnAssign) and isinstance(t.target, ast.Name):
                                columns.add(t.target.id)
            if table:
                tables.setdefault(table, set()).update(columns)
    return tables


def _migration_columns() -> dict:
    """table -> set(columns a migration creates or adds for that table).

    Parsed from the call structure, so a column only counts for the table it
    is actually attached to:

    - ``op.create_table('t', sa.Column('c', ...), ...)``
    - ``op.add_column('t', sa.Column('c', ...))``
    - ``with op.batch_alter_table('t'): batch_op.add_column(sa.Column('c', ...))``
    - the init migration's module-level table list
    """
    known: dict = {}

    def _add(table, column):
        if table and column:
            known.setdefault(table, set()).add(column)

    def _columns_of(nodes, loop_vars=None):
        loop_vars = loop_vars or {}
        cols = set()
        for node in nodes:
            if isinstance(node, ast.Call) and getattr(node.func, 'attr', '') == 'Column':
                if node.args and isinstance(node.args[0], ast.Constant):
                    cols.add(node.args[0].value)
                elif node.args and isinstance(node.args[0], ast.Name):
                    # the column name comes from a loop variable
                    cols.update(loop_vars.get(node.args[0].id, []))
        return cols

    def _walk(node, batch_table=None, loop_vars=None):
        loop_vars = loop_vars or {}
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.For):
                # for column in ('a', 'b'): op.add_column('t', sa.Column(column, ...))
                values = []
                if isinstance(child.iter, (ast.Tuple, ast.List)):
                    values = [e.value for e in child.iter.elts if isinstance(e, ast.Constant)]
                names = {}
                if isinstance(child.target, ast.Name) and values:
                    names[child.target.id] = values
                for stmt in child.body:
                    _walk(stmt, batch_table, {**loop_vars, **names})
                continue
            if isinstance(child, ast.With):
                table = batch_table
                for item in child.items:
                    expr = item.context_expr
                    if (
                        isinstance(expr, ast.Call)
                        and getattr(expr.func, 'attr', '') in ('batch_alter_table', 'batch_alter')
                        and expr.args
                        and isinstance(expr.args[0], ast.Constant)
                    ):
                        table = expr.args[0].value
                for stmt in child.body:
                    _walk(stmt, table, loop_vars)
                continue
            if isinstance(child, ast.Call):
                name = getattr(child.func, 'attr', '')
                if name == 'create_table' and child.args and isinstance(child.args[0], ast.Constant):
                    table = child.args[0].value
                    for column in _columns_of(child.args[1:], loop_vars):
                        _add(table, column)
                    for column in _columns_of(getattr(child, 'keywords', []) and []):
                        _add(table, column)
                    continue
                if name == 'add_column':
                    # op.add_column('table', sa.Column('c', ...))
                    if child.args and isinstance(child.args[0], ast.Constant):
                        table = child.args[0].value
                        for column in _columns_of(child.args[1:], loop_vars):
                            _add(table, column)
                        continue
                    # batch_op.add_column(sa.Column('c', ...)) inside
                    # `with op.batch_alter_table('table')`
                    if batch_table:
                        for column in _columns_of(child.args, loop_vars):
                            _add(batch_table, column)
                        continue
            _walk(child, batch_table, loop_vars)

    for path in sorted(MIGRATIONS.glob('*.py')):
        src = path.read_text()
        try:
            tree = ast.parse(src)
        except SyntaxError:  # pragma: no cover
            continue
        _walk(tree)
        # The init migration builds its tables from a module-level list of
        # (table name, [columns], [...]) tuples.
        for node in ast.walk(tree):
            value = None
            if isinstance(node, ast.Assign):
                value = node.value
            elif isinstance(node, ast.AnnAssign):
                value = node.value
            if isinstance(value, (ast.List, ast.Tuple)):
                for element in value.elts:
                    if (
                        isinstance(element, (ast.Tuple, ast.List))
                        and len(element.elts) >= 2
                        and isinstance(element.elts[0], ast.Constant)
                    ):
                        table = element.elts[0].value
                        for column in _columns_of(
                            element.elts[1].elts if isinstance(element.elts[1], (ast.List, ast.Tuple)) else []
                        ):
                            _add(table, column)
    return known


# The fork's own migrations. Upstream's tables are created by upstream's own
# (squashed, data-driven) migrations; the fork adds columns to its models by
# hand, and that is where a column can be forgotten.
FORK_REVISIONS = {
    '5643b1c2d4f5',
    '7c8d9e0f1a2b',
    'b8c9d0e1f2a3',
    'c4d5e6f7a8b9',
    'c8d9e0f1a2b3',
    'c9d0e1f2a3b4',
    'd1e2f3a4b5c6',
    'd5e6f7a8b9c0',
    'e2f3a4b5c6d7',
    'e7f8a9b0c1d2',
    'f3a4b5c6d7e8',
    'g3h4i5j6k7l8',
    'h4i5j6k7l8m9',
    'kb01embedstatus',
    'kb02mergeheads',
    'kb03mergeheads',
    'kb04mergeheads',
    'kb05mergeheads',
    'kb06mergeheads',
    'kb07mergeheads',
    'kb08metadatascanflags',
}


def _fork_tables() -> set:
    """The tables the fork's own migrations create or extend."""
    tables = set()
    for path in sorted(MIGRATIONS.glob('*.py')):
        src = path.read_text()
        revision = re.search(r"^revision\s*(?::[^=]+)?=\s*['\"]([^'\"]+)", src, re.M)
        if not revision or revision.group(1) not in FORK_REVISIONS:
            continue
        tables.update(re.findall(r"['\"](\w+)['\"]", src))
    return tables


@pytest.mark.parametrize('table', sorted(_fork_tables() & set(_model_tables())))
def test_every_model_column_is_created_by_a_migration(table):
    columns = _model_tables()[table]
    known = _migration_columns().get(table, set())
    missing = sorted(columns - known)
    assert not missing, (
        f'the model declares columns no migration creates: {missing}. '
        'On a database created by migrations they do not exist and any query that '
        'selects the table fails with "column ... does not exist". Add a migration.'
    )
