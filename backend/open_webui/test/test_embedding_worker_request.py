"""Regression tests for the background (non-HTTP) ingestion request.

Production bug: the durable embedding worker built its stand-in request as a
``types.SimpleNamespace(app=app)`` and handed it to ``process_file`` ->
``index_file``, which read ``request.client.host``:

    AttributeError: 'types.SimpleNamespace' object has no attribute 'client'

The worker then treated the AttributeError as a failed embedding, retried
three times and finally REMOVED the user's file from the knowledge base.

These tests cover both ends of the fix:

1. ``index_file`` must not assume a real Starlette request - the caller's IP
   is read defensively, so a request without ``.client`` yields ''.
2. The worker's stand-in request must be complete for everything the
   ingestion path touches.
3. An internal error (a bug on our side) must not be classified as a
   permanent embedding rejection, so it can never remove a user's file.

The tests stay import-light on purpose: ``open_webui.routers.retrieval`` and
``open_webui.utils.embedding_worker`` pull in the whole config/DB stack, so
the helpers they use live in ``open_webui.utils.misc`` and are checked here
directly, plus a source-level guard on the two crash sites.
"""

import asyncio
from pathlib import Path
from types import SimpleNamespace

from fastapi import HTTPException

from open_webui.constants import ERROR_MESSAGES
from open_webui.utils.misc import (
    BackgroundRequest,
    get_client_ip,
    is_internal_error,
    is_permanent_rejection,
    root_cause,
)

_OPEN_WEBUI_DIR = Path(__file__).resolve().parents[1]
_RETRIEVAL_PY = _OPEN_WEBUI_DIR / 'routers' / 'retrieval.py'
_EMBEDDING_WORKER_PY = _OPEN_WEBUI_DIR / 'utils' / 'embedding_worker.py'

# The same markers the embedding worker uses to decide that a file's CONTENT
# can never be embedded (and may therefore be removed).
PERMANENT_REJECTION_MARKERS = (
    'duplicate content',
    ERROR_MESSAGES.EMPTY_CONTENT.lower(),
)


def test_client_ip_of_a_request_without_client_is_empty():
    """The crash: a stand-in request has no ``client`` attribute at all."""
    request = SimpleNamespace(app=object())

    assert get_client_ip(request) == ''


def test_client_ip_of_a_request_with_a_none_client_is_empty():
    assert get_client_ip(SimpleNamespace(app=object(), client=None)) == ''


def test_client_ip_of_a_real_request_is_the_host():
    request = SimpleNamespace(app=object(), client=SimpleNamespace(host='10.0.0.7'))

    assert get_client_ip(request) == '10.0.0.7'


def test_client_ip_of_a_client_without_host_is_empty():
    request = SimpleNamespace(app=object(), client=SimpleNamespace())

    assert get_client_ip(request) == ''


def test_background_request_is_complete_for_the_ingestion_path():
    """Every attribute the ingestion path touches has to exist."""
    app = SimpleNamespace(state=SimpleNamespace())
    request = BackgroundRequest(app)

    assert request.app is app
    assert request.state is not None
    assert request.headers.get('X-Skip-Provider-URLs') is None
    assert request.cookies.get('access_token') is None
    assert request.method == 'POST'
    assert request.url.query == ''
    assert request.url.path
    assert request.scope == {}
    assert request.query_params.get('anything') is None
    assert request.path_params == {}
    assert request.client is None
    assert asyncio.run(request.body()) == b''


def test_background_request_has_no_client_ip():
    assert get_client_ip(BackgroundRequest(SimpleNamespace(state=SimpleNamespace()))) == ''


def test_an_attribute_error_is_an_internal_error():
    try:
        raise AttributeError("'types.SimpleNamespace' object has no attribute 'client'")
    except AttributeError as exc:
        error = exc

    assert is_internal_error(error) is True


def test_an_internal_error_survives_a_re_raised_http_exception():
    """``index_file`` re-raises as HTTPException - the cause must stay visible."""
    try:
        try:
            raise AttributeError("'types.SimpleNamespace' object has no attribute 'client'")
        except AttributeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    except HTTPException as exc:
        error = exc

    assert isinstance(error, HTTPException)
    assert isinstance(root_cause(error), AttributeError)
    assert is_internal_error(error) is True


def test_a_value_error_is_not_an_internal_error():
    assert is_internal_error(ValueError('Duplicate content detected.')) is False


def test_a_provider_failure_is_not_an_internal_error():
    assert is_internal_error(TimeoutError('embedding request timed out')) is False


def test_only_a_content_rejection_is_a_permanent_rejection():
    assert is_permanent_rejection(ERROR_MESSAGES.DUPLICATE_CONTENT, PERMANENT_REJECTION_MARKERS) is True
    assert is_permanent_rejection(ERROR_MESSAGES.EMPTY_CONTENT, PERMANENT_REJECTION_MARKERS) is True
    assert is_permanent_rejection('Duplicate content detected.', PERMANENT_REJECTION_MARKERS) is True


def test_an_internal_error_is_never_a_permanent_rejection():
    detail = "'types.SimpleNamespace' object has no attribute 'client'"

    assert is_permanent_rejection(detail, PERMANENT_REJECTION_MARKERS) is False
    assert is_permanent_rejection('Embedding request timed out', PERMANENT_REJECTION_MARKERS) is False


def test_retrieval_never_reads_request_client_directly():
    """The crash site: index_file must not touch ``request.client``."""
    source = _RETRIEVAL_PY.read_text(encoding='utf-8')

    assert 'request.client' not in source
    assert 'get_client_ip(request)' in source


def test_the_worker_uses_the_background_request():
    """The worker must not hand a bare namespace to the ingestion path."""
    source = _EMBEDDING_WORKER_PY.read_text(encoding='utf-8')

    assert 'SimpleNamespace(app=app)' not in source
    assert 'BackgroundRequest(app)' in source


# --------------------------------------------------------------------------------------
# A file whose stored bytes are gone
# --------------------------------------------------------------------------------------


def test_a_missing_stored_file_is_recognised_through_the_wrapper_chain():
    import tempfile
    from pathlib import Path

    from open_webui.retrieval.loaders.local import TextLoader
    from open_webui.utils.misc import is_missing_source_file

    # The exact production chain: the loader wraps FileNotFoundError in
    # RuntimeError, index_file wraps that in HTTPException ... from e.
    with tempfile.TemporaryDirectory() as tmp:
        missing = str(Path(tmp) / 'gone.md')
        try:
            TextLoader(file_path=missing).load()
        except RuntimeError as loader_error:
            try:
                raise HTTPException(400, 'Error loading') from loader_error
            except HTTPException as wrapped:
                assert is_missing_source_file(wrapped)
                assert is_missing_source_file(loader_error)
        else:
            raise AssertionError('the loader should fail on a missing file')


def test_an_ordinary_failure_is_not_a_missing_file():
    from open_webui.utils.misc import is_missing_source_file

    assert not is_missing_source_file(RuntimeError('Error loading /x'))
    try:
        raise ValueError('bad') from KeyError('k')
    except ValueError as exc:
        assert not is_missing_source_file(exc)


def test_worker_and_index_file_handle_a_missing_stored_file():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    worker = (root / 'utils/embedding_worker.py').read_text()
    retrieval = (root / 'routers/retrieval.py').read_text()

    # The worker marks the link failed once, without spending the attempt budget.
    i = worker.index('if is_missing_source_file(e):')
    assert "'failed'" in worker[i : i + 900]
    assert 'record_embedding_failure' not in worker[i : worker.index('if is_internal_error(e):')]
    # A file with its text already extracted is not extracted again.
    assert "!= 'completed' and not has_stored_content" in worker
    # index_file reports it once without a stack and with a message naming the path.
    j = retrieval.index('if is_missing_source_file(e):')
    block = retrieval[j : j + 900]
    assert 'log.warning' in block and 'log.exception' not in block.split('else:')[0]
    assert 'missing_source_file_error(file.path)' in block
    # The periodic sweep leaves such links alone; the manual retry still re-queues them.
    knowledge_model = (root / 'models/knowledge.py').read_text()
    i = knowledge_model.index('async def requeue_failed_embeddings_with_budget')
    sweep = knowledge_model[i : knowledge_model.index('async def requeue_failed_embeddings(', i + 10)]
    assert 'MISSING_SOURCE_FILE_ERROR' in sweep


def test_github_sync_refetches_an_unchanged_file_missing_from_storage():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    sync = (root / 'retrieval/github_sync.py').read_text()
    assert 'if _stored_file_available(existing):' in sync
    assert "'repaired': 0" in sync
