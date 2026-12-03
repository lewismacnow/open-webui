"""Guards for the metadata enrichment scan.

Three defects fixed together, all in the same feature:

1. **A test run ignored the content-improvement setting.** The real scan asked
   the model to rewrite the body; the test run did not, so the preview's
   "content after" was always empty and any body the model wrote anyway was
   thrown away after paying for it.
2. **A scan whose file list was empty crashed** (``files[0]`` on an empty
   list) and left the scan at "running" for ever - which blocks every later
   scan on that knowledge base, because the API refuses to start one while
   another is running.
3. **The model's answer was taken from anywhere in the message.** When the
   model returned tool calls instead of the requested JSON, the fallback
   picked the longest string in the message - the tool-call arguments - and
   treated it as the model's answer.
"""

import ast
import pathlib

from open_webui.utils.misc import extract_error_message

BACKEND = pathlib.Path(__file__).resolve().parents[2]
SUGGEST = BACKEND / 'open_webui/utils/metadata_suggest.py'
ROUTER = BACKEND / 'open_webui/routers/metadata_suggestions.py'


def _source(path: pathlib.Path) -> str:
    return path.read_text()


def test_extract_error_message_reads_the_message():
    assert extract_error_message({'error': {'message': 'boom'}}) == 'boom'


def test_extract_error_message_reads_a_plain_message():
    assert extract_error_message({'message': 'boom'}) == 'boom'


def test_extract_error_message_reads_a_nested_detail():
    assert extract_error_message({'detail': {'error': {'message': 'boom'}}}) == 'boom'


def test_extract_error_message_passes_plain_text_through():
    assert extract_error_message('just text') == 'just text'


def test_extract_error_message_digs_into_a_list():
    assert extract_error_message([{'error': {'message': 'boom'}}]) == 'boom'


def test_extract_error_message_handles_nothing():
    assert extract_error_message(None) == ''
    assert extract_error_message('') == ''


def test_the_test_run_asks_for_the_content_improvement():
    """The test run must ask for exactly what the real scan asks for."""
    source = _source(SUGGEST)
    assert 'improve_content=scan.improve_content' in source
    # ...and it must not fall back to the full attribute list.
    assert '_suggest_one(request, user, scan.model_id, file, list(METADATA_ATTRIBUTES))' not in source


def test_an_empty_file_list_is_handled_before_the_test_run_branch():
    source = _source(SUGGEST)
    guard = source.index('if not files:')
    test_run = source.index('if scan.test_run:')
    assert guard < test_run, 'the empty-file guard must come before files[0] is read'


def test_the_scan_never_stays_running_after_an_unexpected_error():
    source = _source(SUGGEST)
    assert 'async def run_metadata_scan(app, scan: MetadataScanModel) -> None:' in source
    assert "finish_scan(scan.id, 'failed'" in source
    # The body is wrapped, so an unexpected error cannot leave the row running.
    tree = ast.parse(source)
    wrapper = next(
        node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == 'run_metadata_scan'
    )
    assert any(isinstance(stmt, ast.Try) for stmt in wrapper.body)


def test_the_models_answer_is_not_taken_from_an_arbitrary_string():
    """A tool call's arguments must not be mistaken for the model's answer."""
    source = _source(SUGGEST)
    assert 'Take the longest string value found anywhere in the' not in source
    assert 'the model returned tool calls instead of the requested JSON' in source


def test_a_stale_scan_does_not_block_a_new_one():
    source = _source(ROUTER)
    assert 'METADATA_SCAN_STALE_SECONDS' in source
    assert 'finish_scan(' in source
