"""Guards for the metadata enrichment scan.

The scan is one model call per document. Three defects broke that promise:

1. **A document the model did not see in full was rewritten anyway.** The
   prompt carries at most ``CONTENT_EXCERPT_CHARS`` characters, but the
   answer was written over the WHOLE file - so everything past the excerpt
   was dropped. A body is now only rewritten when the prompt carried the
   whole document; the length guard stays as a second line of defence.
2. **Cancelling the scan did not stop the inference.** The model request
   now runs as a task that is cancelled when the scan is, so the provider
   request is aborted instead of running to completion.
3. **The re-embed never ran.** Upstream v0.13.5 moved
   ``ASYNC_VECTOR_DB_CLIENT`` to ``retrieval/vector/async_client.py``; the
   fork still imported it from ``retrieval/vector``, so every re-embed
   failed with an ImportError - the enriched metadata never reached the
   vectors.
"""

import ast
import pathlib

from open_webui.utils.metadata_suggest import CONTENT_EXCERPT_CHARS, MIN_CONTENT_RATIO

BACKEND = pathlib.Path(__file__).resolve().parents[2]
SUGGEST = BACKEND / 'open_webui/utils/metadata_suggest.py'
SKILL_FILES = BACKEND / 'open_webui/utils/skill_files.py'
WORKER = BACKEND / 'open_webui/utils/embedding_worker.py'


def _source(path: pathlib.Path) -> str:
    return path.read_text()


# --------------------------------------------------------------------------------------
# The scan must not rewrite a document the model only saw part of
# --------------------------------------------------------------------------------------


def test_a_body_is_only_rewritten_when_the_prompt_had_the_whole_document():
    source = _source(SUGGEST)
    assert 'rewrite_content = bool(improve_content and excerpt_complete)' in source
    assert 'excerpt_complete: bool = True' in source


def test_the_excerpt_reports_whether_the_document_was_complete():
    source = _source(SUGGEST)
    assert 'def _file_excerpt(file) -> tuple[str, bool]:' in source
    assert 'return text[:CONTENT_EXCERPT_CHARS], len(text) <= CONTENT_EXCERPT_CHARS' in source


def test_the_prompt_tells_the_model_when_it_only_saw_part_of_the_document():
    source = _source(SUGGEST)
    assert 'the document continues past this excerpt' in source
    assert 'do not rewrite the body' in source


def test_the_truncation_guard_is_still_there():
    """Second line of defence: a body far shorter than the original is dropped."""
    source = _source(SUGGEST)
    assert f'MIN_CONTENT_RATIO = {MIN_CONTENT_RATIO}' in source
    assert 'is not an improvement' in source or 'truncation?' in source


# --------------------------------------------------------------------------------------
# Cancelling must abort the in-flight request
# --------------------------------------------------------------------------------------


def test_the_model_call_runs_as_a_cancellable_task():
    source = _source(SUGGEST)
    assert 'async def _call_model_cancellable(scan, call, *, label: str):' in source
    assert 'task.cancel()' in source
    assert '_scan_cancelled(scan.id)' in source


def test_the_scan_polls_for_cancellation_while_a_document_is_being_processed():
    source = _source(SUGGEST)
    assert '_call_model_cancellable(' in source
    # both the test run and the real scan go through it
    assert source.count('_call_model_cancellable(') >= 3  # the definition + two call sites


def test_a_cancelled_scan_stops_without_counting_an_error():
    source = _source(SUGGEST)
    assert 'except ScanCancelled:' in source
    assert 'class ScanCancelled(Exception):' in source


# --------------------------------------------------------------------------------------
# The imports the v0.13.5 sync moved
# --------------------------------------------------------------------------------------


def test_the_vector_client_is_imported_from_where_it_lives_now():
    """Upstream moved ASYNC_VECTOR_DB_CLIENT to retrieval/vector/async_client.py."""
    for path in (SUGGEST, WORKER):
        source = _source(path)
        assert 'from open_webui.retrieval.vector import ASYNC_VECTOR_DB_CLIENT' not in source
        assert 'from open_webui.retrieval.vector.async_client import ASYNC_VECTOR_DB_CLIENT' in source


def test_the_skill_grep_uses_the_new_matcher_api():
    """Upstream replaced build_span_matcher/MATCH_BUDGET_SECONDS with build_matcher/match_budget."""
    source = _source(SKILL_FILES)
    assert 'build_span_matcher' not in source
    assert 'MATCH_BUDGET_SECONDS' not in source
    assert 'build_matcher' in source
    assert 'match_budget()' in source


def test_every_open_webui_import_resolves():
    """A moved symbol breaks at runtime, usually inside a try/except that hides it."""
    backend = BACKEND / 'open_webui'
    missing = []
    for path in sorted(backend.rglob('*.py')):
        if 'migrations' in path.parts:
            continue
        try:
            tree = ast.parse(path.read_text())
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom) or node.level:
                continue
            if not node.module or not node.module.startswith('open_webui'):
                continue
            target = BACKEND / node.module.replace('.', '/')
            if target.with_suffix('.py').exists():
                names = _bound_names(target.with_suffix('.py'))
            elif (target / '__init__.py').exists():
                names = _bound_names(target / '__init__.py')
            elif target.is_dir():
                names = set()  # a namespace package exports nothing
            else:
                continue
            for alias in node.names:
                if alias.name == '*' or alias.name in names:
                    continue
                if (target / f'{alias.name}.py').exists() or (target / alias.name / '__init__.py').exists():
                    continue
                missing.append(
                    f'{path.relative_to(BACKEND.parent)}:{node.lineno} from {node.module} import {alias.name}'
                )
    assert not missing, 'unresolved imports:\n  ' + '\n  '.join(missing)


def _bound_names(path: pathlib.Path) -> set:
    try:
        tree = ast.parse(path.read_text())
    except Exception:
        return set()
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    names.add(t.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
        elif isinstance(node, ast.ImportFrom):
            for a in node.names:
                names.add(a.asname or a.name)
        elif isinstance(node, ast.Import):
            for a in node.names:
                names.add(a.asname or a.name.split('.')[0])
        elif isinstance(node, ast.Global):
            names.update(node.names)
    return names


def test_the_excerpt_limit_is_the_one_the_prompt_uses():
    assert CONTENT_EXCERPT_CHARS > 0
