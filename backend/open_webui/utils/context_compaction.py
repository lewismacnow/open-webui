from __future__ import annotations

import copy
import logging
import re
from dataclasses import dataclass
from itertools import takewhile
from typing import Any

from fastapi.responses import JSONResponse
from open_webui.models.chats import Chats
from open_webui.models.config import Config
from open_webui.utils.chat_id import is_saved_chat_id
from open_webui.utils.json_codec import JSONCodec
from open_webui.utils.misc import (
    convert_output_to_messages,
    get_content_from_message,
    get_last_user_message,
    get_message_list,
    is_empty_reply,
)
from open_webui.utils.payload import apply_params_to_form_data
from open_webui.utils.task import (
    prompt_template,
    prompt_variables_template,
    replace_messages_variable,
    replace_prompt_variable,
)

log = logging.getLogger(__name__)

_TIKTOKEN_ENC = None
_TIKTOKEN_AVAILABLE = None  # None = unknown, True/False after first attempt

BASE64_DATA_URI_RE = re.compile(r'data:[\w/+.;=%-]*;base64,[A-Za-z0-9+/=]*')

DEFAULT_CONTEXT_COMPACTION_PROMPT = """### Task:
Summarize the conversation history that will be compacted out of the active chat context.

### Instructions:
- Preserve key decisions, user preferences, and constraints.
- Preserve files, artifacts, tool results, and code changes that matter going forward.
- Preserve the current task state, unresolved questions, and next steps.
- Be factual and specific. Do not invent details.
- Keep the summary concise, but complete enough for the assistant to continue without the removed messages.

### Previous Summary:
{{PREVIOUS_SUMMARY}}

### Messages Being Compacted:
{{COMPACTED_MESSAGES}}

### Recent Messages Kept In Context:
{{RECENT_MESSAGES}}"""


@dataclass(frozen=True)
class MessageSplit:
    """A request's messages divided at the compaction boundary."""

    system_messages: list[dict]
    summary: str | None
    compacted: list[dict]
    messages: list[dict]


async def split_messages(messages: list[dict], metadata: dict, system_prompt: str = '') -> MessageSplit:
    """Divide messages at the compaction boundary; under the threshold nothing is compacted.

    Fork additions on top of upstream's split: the trigger threshold follows the model's
    declared context window (``context_window_ratio``), retention is a COUNT of recent
    messages, an over-budget history with nothing older to summarise is trimmed instead
    of sent oversized, and the expensive details are dropped from all but the most recent
    retained messages.
    """
    config = await _load_config()
    if not config['enable']:
        return MessageSplit([], None, [], messages)

    system_messages = [messages[0]] if messages and messages[0].get('role') == 'system' else []
    messages = messages[1:] if system_messages else []

    messages, summary = _apply_latest_summary_checkpoint(messages)
    system_prompt = system_prompt or (get_content_from_message(system_messages[0]) if system_messages else '')
    token_threshold = _resolve_token_threshold(
        config['token_threshold'],
        config['token_cap'],
        metadata,
        config['context_window_ratio'],
    )
    if token_threshold <= 0 or _estimate_request_tokens(messages, system_prompt, summary) <= token_threshold:
        return MessageSplit(system_messages, summary, [], messages)

    # A tool loop's messages carry the turn's summary only in the system message.
    summary = summary or metadata.get('context_summary')
    boundary = _find_compaction_boundary(messages, config['keep_recent_messages'])
    if not messages[:boundary]:
        # Over budget, but there is nothing older to summarise away (the history is
        # still inside the retention window). Trim the expensive parts of the window
        # instead of shipping an over-budget request - this is what keeps a long
        # agent turn inside its budget.
        trimmed, _dropped = _enforce_context_budget(messages, system_prompt, summary, token_threshold)
        return MessageSplit(system_messages, summary, [], trimmed)
    if not messages[boundary:]:
        return MessageSplit(system_messages, summary, [], messages)

    # The retained window keeps the last N messages, but the expensive parts inside it
    # - the model's reasoning and the verbose tool payloads - are only kept for the
    # most recent few. Everything older was summarised into the summary. The call the
    # retained window starts from is never stripped: a tool-loop checkpoint anchors to it.
    recent = messages[boundary:]
    recent = _strip_old_details(
        recent,
        config['keep_recent_reasoning'],
        config['keep_recent_tool_calls'],
        keep_call_ids=_boundary_call_ids(recent),
    )
    return MessageSplit(system_messages, summary, messages[:boundary], recent)


def _boundary_call_ids(messages: list[dict]) -> set[str] | None:
    """Call ids of the first retained message's own tool batch, when it has one."""
    first = messages[0] if messages else {}
    ids = {
        item.get('call_id') or item.get('id')
        for item in (first.get('output') or [])
        if isinstance(item, dict) and item.get('type') == 'function_call'
    }
    return ids or None


async def compact_messages(
    request,
    form_data: dict | None,
    user,
    split: MessageSplit,
    metadata: dict,
    model_id: str,
    models: dict,
    bypass_system_prompt: bool = False,
) -> tuple[list[dict], str | None, list[dict]]:
    """Fold the split's compacted messages into its summary."""
    if not split.compacted:
        return [*split.system_messages, *split.messages], split.summary, []

    new_summary = await _generate_summary(
        request,
        form_data,
        user,
        model_id,
        models,
        split.compacted,
        split.messages,
        split.summary,
        (await _load_config())['prompt_template'],
        bypass_system_prompt,
    )

    chat_id = metadata.get('chat_id')
    checkpoint = split.messages[0]
    checkpoint_message_id = checkpoint.get('id') or metadata.get('user_message_id') or metadata.get('message_id')

    # Fork: did the compaction actually buy us anything? If the retained window plus the
    # summary is no smaller than what we started with, compaction cannot rescue this
    # conversation - it will keep re-triggering on every turn and each attempt costs a
    # full-context LLM call. Say so explicitly.
    config = await _load_config()
    system_prompt = get_content_from_message(split.system_messages[0]) if split.system_messages else ''
    token_threshold = _resolve_token_threshold(
        config['token_threshold'], config['token_cap'], metadata, config['context_window_ratio']
    )
    pre_tokens = _estimate_tokens(system_prompt) + _estimate_tokens(split.summary or '') + _estimate_messages_tokens(
        [*split.compacted, *split.messages]
    )
    post_tokens = _estimate_tokens(system_prompt) + _estimate_tokens(new_summary) + _estimate_messages_tokens(
        split.messages
    )
    if post_tokens >= pre_tokens:
        log.warning(
            'Context compaction did not reduce the context (chat=%s): ~%d tokens before, ~%d after '
            '(threshold=%d, keeping the last %d messages). The retained window is already larger '
            'than the budget - keep fewer recent messages, lower the token threshold, or start a new chat.',
            chat_id,
            pre_tokens,
            post_tokens,
            token_threshold,
            config['keep_recent_messages'],
        )
    elif post_tokens > token_threshold:
        log.warning(
            'Context compaction left the context above the threshold (chat=%s): ~%d tokens after '
            'compaction, threshold=%d. Compaction will re-run on the next turn.',
            chat_id,
            post_tokens,
            token_threshold,
        )

    # Only whole-turn user boundaries correspond to persisted chat checkpoints.
    if checkpoint.get('role') == 'user' and is_saved_chat_id(chat_id) and checkpoint_message_id:
        await Chats.upsert_message_to_chat_by_id_and_message_id(
            chat_id,
            checkpoint_message_id,
            {'contextSummary': new_summary},
            touch=False,
        )
    elif checkpoint.get('role') != 'user' and not checkpoint.get('tool_calls'):
        # The summary is persisted ON the first retained message, and the checkpoint is
        # only written for a user message (a whole-turn boundary) or, inside a tool
        # loop, on the tool call the retained window starts from. Any other boundary
        # would produce a summary that is silently thrown away - make that loud.
        log.warning(
            'Context compaction produced a summary but the first retained message is neither a '
            'user turn nor a tool call (role=%r); the summary was not checkpointed and the '
            'context will not shrink.',
            checkpoint.get('role'),
        )

    log.info(
        'Compacted chat context for chat=%s checkpoint=%s response=%s dropped=%d kept=%d summary_chars=%d',
        chat_id,
        checkpoint_message_id,
        metadata.get('message_id'),
        len(split.compacted),
        len(split.messages),
        len(new_summary),
    )

    if chat_id and metadata.get('message_id') and checkpoint.get('role') == 'user':
        from open_webui.socket.main import get_event_emitter

        event_emitter = await get_event_emitter(metadata)
        await event_emitter(
            {
                'type': 'context_compaction',
                'data': {'checkpoint_message_id': checkpoint.get('id'), 'context_summary': new_summary},
            }
        )

    # Fork: the compaction must leave the context INSIDE the budget - if the retained
    # window alone is still too big, trim it. Otherwise the request goes out oversized
    # and the provider rejects it, which is exactly the "ran out of context" failure
    # this is meant to prevent.
    retained, _dropped = _enforce_context_budget(
        [*split.messages],
        system_prompt,
        new_summary,
        token_threshold,
        keep_call_ids=_boundary_call_ids(split.messages),
    )

    return [*split.system_messages, *retained], new_summary, split.compacted


async def apply_summary_checkpoint(messages: list[dict]) -> tuple[list[dict], str | None]:
    if not (await _load_config())['enable']:
        return messages, None

    system_messages = [messages[0]] if messages and messages[0].get('role') == 'system' else []
    messages = messages[1:] if system_messages else messages

    messages, summary = _apply_latest_summary_checkpoint(messages)
    return [*system_messages, *messages], summary


async def compact_chat_branch(request, user, chat: Any, model_id: str, models: dict) -> dict:
    config = await _load_config()
    if not config['enable']:
        return {'ok': True, 'compacted': False, 'reason': 'disabled'}

    chat_data = chat.chat or {}
    history = chat_data.get('history') or {}
    current_id = getattr(chat, 'current_message_id', None) or history.get('currentId')
    if not current_id:
        current_id = chat_data.get('currentId') or chat_data.get('branchPointMessageId')
    if not current_id and isinstance(chat_data.get('messages'), list) and chat_data['messages']:
        current_id = chat_data['messages'][-1].get('id')
    if not current_id:
        return {'ok': True, 'compacted': False, 'reason': 'empty'}

    messages_map = await Chats.get_messages_map_by_chat_id(chat.id)
    if not messages_map:
        messages_map = history.get('messages') or {}

    # A summary on an empty reply would be left out of the next request along with the reply.
    while current_id and is_empty_reply(messages_map.get(current_id) or {}):
        current_id = messages_map[current_id].get('parentId')
    if not current_id:
        return {'ok': True, 'compacted': False, 'reason': 'empty'}

    history, summary = _apply_latest_summary_checkpoint(get_message_list(messages_map, current_id))
    compacted, messages = history[:-1], history[-1:]
    if not compacted:
        return {'ok': True, 'compacted': False, 'reason': 'too_short'}

    new_summary = await _generate_summary(
        request,
        None,
        user,
        model_id,
        models,
        compacted,
        messages,
        summary,
        config['prompt_template'],
    )
    await Chats.upsert_message_to_chat_by_id_and_message_id(
        chat.id, current_id, {'contextSummary': new_summary}, touch=False
    )

    return {
        'ok': True,
        'compacted': True,
        'dropped_messages': len(compacted),
        'kept_messages': len(messages),
        'summary_chars': len(new_summary),
    }


async def _load_config() -> dict:
    values = await Config.get_many(
        'chat.context_compaction.enable',
        'chat.context_compaction.token_threshold',
        'chat.context_compaction.token_cap',
        'chat.context_compaction.retention_percentage',
        'chat.context_compaction.keep_recent_messages',
        'chat.context_compaction.keep_recent_reasoning',
        'chat.context_compaction.keep_recent_tool_calls',
        'chat.context_compaction.context_window_ratio',
        'chat.context_compaction.prompt_template',
    )
    token_threshold = _parse_positive_int(values.get('chat.context_compaction.token_threshold')) or 80000
    return {
        'enable': bool(values.get('chat.context_compaction.enable', False)),
        'token_threshold': token_threshold,
        # Fork: an independent absolute ceiling. Unset means "no ceiling" - it must not
        # default to the threshold, or it would clamp the window-derived value back
        # down to the global guess.
        'token_cap': _parse_positive_int(values.get('chat.context_compaction.token_cap')),
        'retention_percentage': _clamp_retention_percentage(values.get('chat.context_compaction.retention_percentage')),
        # Fork: retention after compaction is expressed as COUNTS of recent items, not
        # as a percentage of the history.
        'keep_recent_messages': _parse_positive_int(values.get('chat.context_compaction.keep_recent_messages')) or 12,
        'keep_recent_reasoning': _clamp_keep_count(values.get('chat.context_compaction.keep_recent_reasoning'), 3),
        'keep_recent_tool_calls': _clamp_keep_count(values.get('chat.context_compaction.keep_recent_tool_calls'), 5),
        'context_window_ratio': _clamp_context_window_ratio(values.get('chat.context_compaction.context_window_ratio')),
        'prompt_template': values.get('chat.context_compaction.prompt_template', '') or '',
    }


def _parse_positive_int(value: Any) -> int | None:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _clamp_retention_percentage(value: Any) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = 40
    return min(50, max(10, parsed))


def _clamp_keep_count(value: Any, default: int) -> int:
    """A retention count: 0 is meaningful (keep none), so only negatives clamp."""
    parsed = _parse_positive_int(value)
    if parsed is None:
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            parsed = default
    return max(0, parsed)


def _clamp_context_window_ratio(value: Any) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        parsed = 0.8
    return min(0.95, max(0.1, parsed))


def _model_context_window(metadata: dict) -> int | None:
    """The context window (in tokens) declared for the chatting model, if known.

    Models may declare ``params.context_window`` (Admin > Workspace > Models >
    Advanced Params). Nothing in Open WebUI knows a provider's real context
    length, so this is the only way to tie the compaction threshold to the
    window the model actually has.

    Read from ``metadata['params']`` first: the model registry strips
    ``info.params`` down to ``model_controls``, so the registry copy of the
    model never carries it. The request path copies it out of the model row
    into ``metadata['params']`` instead. The registry is still checked as a
    fallback for callers that do not go through that path.
    """
    params = metadata.get('params') or {}
    if isinstance(params, dict):
        window = _parse_positive_int(params.get('context_window'))
        if window:
            return window

    model = metadata.get('model') or {}
    if not isinstance(model, dict):
        return None
    info = model.get('info') or {}
    if not isinstance(info, dict):
        return None
    model_params = info.get('params') or {}
    if not isinstance(model_params, dict):
        return None
    return _parse_positive_int(model_params.get('context_window'))


def _resolve_token_threshold(
    global_threshold: int,
    global_cap: int,
    metadata: dict,
    context_window_ratio: float = 0.8,
) -> int:
    """Resolve the token count at which compaction triggers.

    Precedence:
      1. An explicit threshold (chat params, else the model's
         ``params.compact_token_threshold``) - always wins.
      2. Otherwise, if the chatting model declares a context window, derive
         the threshold from it (``window * ratio``). This is what keeps a
         32k model from being compacted at 80k tokens.
      3. Otherwise fall back to the global threshold.

    The token cap is an absolute ceiling applied to whichever rule won. It is
    unset by default (no ceiling) so it never silently clamps the
    window-derived value back to the global guess.
    """
    cap = global_cap if isinstance(global_cap, int) and global_cap > 0 else None

    def _apply(value: int) -> int:
        return min(value, cap) if cap else value

    params = metadata.get('params') or {}
    configured_threshold = _parse_positive_int(params.get('compact_token_threshold') if isinstance(params, dict) else None)
    if configured_threshold:
        return _apply(configured_threshold)

    window = _model_context_window(metadata)
    if window:
        derived = int(window * context_window_ratio)
        if derived > 0:
            return _apply(derived)

    return _apply(global_threshold)


def _usage_token_count(usage: dict) -> int:
    prompt_tokens = int(usage.get('prompt_tokens') or usage.get('prompt_eval_count') or 0)
    if not prompt_tokens and (usage.get('prompt_n') is not None or usage.get('cache_n') is not None):
        prompt_tokens = int(usage.get('prompt_n') or 0) + int(usage.get('cache_n') or 0)
    if not prompt_tokens:
        prompt_tokens = int(usage.get('input_tokens') or 0)

    completion_tokens = int(
        usage.get('completion_tokens')
        or usage.get('output_tokens')
        or usage.get('eval_count')
        or usage.get('predicted_n')
        or 0
    )
    return prompt_tokens + completion_tokens


async def get_chat_context_usage(
    chat: Any,
    model_id: str | None = None,
    models: dict | None = None,
) -> dict | None:
    config = await _load_config()
    if not config['enable']:
        return None

    chat_data = chat.chat or {}
    history = chat_data.get('history') or {}
    current_id = getattr(chat, 'current_message_id', None) or history.get('currentId')
    if not current_id:
        current_id = chat_data.get('currentId') or chat_data.get('branchPointMessageId')
    if not current_id and isinstance(chat_data.get('messages'), list) and chat_data['messages']:
        current_id = chat_data['messages'][-1].get('id')

    # A chat created for an upload has no messages yet; its threshold is still needed.
    messages_map = await Chats.get_messages_map_by_chat_id(chat.id)
    messages = get_message_list(messages_map or history.get('messages') or {}, current_id)

    params = ((chat.chat or {}).get('params') or {}).copy()
    if model_id:
        params['model'] = model_id
    # Fork: resolve the threshold exactly the way the request path does, so the
    # percentage shown always matches the number that fires compaction - including
    # a threshold derived from the model's declared context window.
    model = (models or {}).get(model_id) if model_id else None
    metadata = {'params': params, 'model': model or {}}
    threshold = _resolve_token_threshold(
        config['token_threshold'],
        config['token_cap'],
        metadata,
        config['context_window_ratio'],
    )
    messages, summary = _apply_latest_summary_checkpoint(messages)

    system_prompt = params.get('system') or ''
    if not system_prompt:
        system_message = next((m for m in messages if m.get('role') == 'system'), None)
        system_prompt = get_content_from_message(system_message) if system_message else ''

    tokens, source = _estimate_context_tokens(messages, system_prompt, summary)
    return _build_context_usage(tokens, threshold, source)


def _build_context_usage(tokens: int, threshold: int, source: str = 'estimated') -> dict:
    return {
        'tokens': tokens,
        'estimated_tokens': tokens,
        'threshold': threshold,
        'percent': round((tokens / threshold) * 100) if threshold > 0 else 0,
        'source': source,
    }


def _get_context_summary_from_message(message: dict) -> str | None:
    value = message.get('contextSummary') or message.get('context_summary')
    return value if isinstance(value, str) and value.strip() else None


def _apply_latest_summary_checkpoint(messages: list[dict]) -> tuple[list[dict], str | None]:
    for idx in range(len(messages) - 1, -1, -1):
        message = messages[idx]
        if value := _get_context_summary_from_message(message):
            # Rerun without the summary so a tool-loop reply keeps its mid-turn trim.
            if message.get('output'):
                [trimmed_message], _ = _apply_latest_summary_checkpoint(
                    [{**message, 'contextSummary': None, 'context_summary': None}]
                )
                message = {**message, 'output': trimmed_message['output']}
            return [message, *messages[idx + 1 :]], value

        marker = next(
            (
                item
                for item in reversed(message.get('output') or [])
                if item.get('type') == 'open_webui:context_compaction' and item.get('summary')
            ),
            None,
        )
        if not marker:
            continue

        # A tool-loop checkpoint can retain output from an earlier reply.
        for cut_idx in range(idx, -1, -1):
            output = messages[cut_idx].get('output') or []
            start = next(
                (
                    position
                    for position, item in enumerate(output)
                    if item.get('type') == 'function_call' and item.get('call_id') == marker['call_id']
                ),
                None,
            )
            if start is None:
                # A summary saved inside the retained rounds was written after this marker.
                if cut_idx < idx and _get_context_summary_from_message(messages[cut_idx]):
                    break
            else:
                while start and output[start - 1].get('type') != 'function_call_output':
                    start -= 1
                return [
                    *messages[max(0, cut_idx - 1) : cut_idx],
                    {
                        **messages[cut_idx],
                        'output': [
                            item for item in output[start:] if item.get('type') != 'open_webui:context_compaction'
                        ],
                    },
                    *messages[cut_idx + 1 :],
                ], marker['summary']

    return messages, None


def _estimate_request_tokens(messages: list[dict], system_prompt: str, summary: str | None) -> int:
    """Tokens a request with these messages takes, counted from the latest reply that reports its usage."""
    return _estimate_context_tokens(messages, system_prompt, summary)[0]


def _estimate_context_tokens(
    messages: list[dict],
    system_prompt: str,
    summary: str | None,
) -> tuple[int, str]:
    """Estimate the context size and report how it was arrived at.

    Prefers the last recorded provider ``usage`` (real numbers) and falls back
    to a tiktoken estimate. Both the trigger and the context indicator use
    this, so the percentage the admin sees always matches the number that
    actually fires compaction.

    Fork: once a compaction summary exists the usage checkpoints are NOT used.
    A usage block records the context size as it was when that message was
    sent - and the assistant messages kept in the retained window were sent
    BEFORE the compaction, when the history was still much larger. Trusting
    one of those reports the pre-compaction size, so the context appears never
    to shrink. After a compaction the context is exactly the system prompt +
    the summary + the retained window, which is what is measured here.
    """
    if not summary:
        for idx in range(len(messages) - 1, -1, -1):
            # The recorded usage already includes the system prompt and the
            # previous summary - they were part of the request it measured.
            if tokens := _reported_tokens(messages[idx]):
                return tokens + _estimate_messages_tokens(messages[idx + 1 :]), 'usage'

    estimated = _estimate_tokens(system_prompt) + _estimate_tokens(summary or '') + _estimate_messages_tokens(messages)
    return estimated, 'estimated'


def _reported_tokens(message: dict) -> int:
    """Tokens the provider reported for this reply, or 0 when it reported none."""
    usage = message.get('usage') or (message.get('info') or {}).get('usage')
    if not isinstance(usage, dict) or not (tokens := _usage_token_count(usage)):
        return 0
    # Tool results that end the reply came back after the report, e.g. ones too long for the model to answer.
    outputs = takewhile(lambda item: item.get('type') == 'function_call_output', reversed(message.get('output') or []))
    return tokens + sum(_estimate_tokens(item) for item in outputs)


def _find_compaction_boundary(messages: list[dict], keep_recent_messages: int = 12) -> int:
    """Index where the retained (verbatim) window starts.

    Fork: retention is a COUNT of recent messages, not a percentage of the
    history: the last ``keep_recent_messages`` messages are kept, everything
    before is summarised away.

    The boundary always lands on a USER turn. That is not cosmetic: the
    summary is persisted as a checkpoint on the FIRST RETAINED message, and
    the checkpoint is only written when that message is a user message (a
    whole-turn boundary). A boundary in the middle of a turn would produce
    a summary that was silently thrown away - the compaction would run, the
    context would not shrink, and the status indicator would sit at the same
    percentage forever.

    Upstream v0.13.5 addition: inside a tool loop there may be no earlier user
    turn to cut at. Then the cut falls between tool-call batches (upstream's
    rule), keeping each call/result batch together, so a long agent turn can
    still be compacted mid-turn; the tool-loop checkpoint anchors to the call
    the retained window starts from.
    """
    keep = max(2, keep_recent_messages)
    target = max(1, len(messages) - keep)
    if target >= len(messages):
        return 0

    # The first user turn is excluded: compacting up to it would compact
    # nothing, so there is no point.
    user_turns = [idx for idx, message in enumerate(messages) if message.get('role') == 'user'][1:]
    candidates = [idx for idx in user_turns if idx <= target]
    if not candidates:
        if any(message.get('role') == 'tool' for message in messages):
            batches = [
                idx for idx, message in enumerate(messages) if message.get('role') == 'assistant' and message.get('tool_calls')
            ][1:]
            return next((idx for idx in reversed(batches) if idx <= target), 0)
        return 0
    # The first later user turn stays a valid boundary even inside the
    # retained share (upstream): never compact less than one whole turn.
    return min(candidates[-1], max(0, len(messages) - 1))


def _has_tool_output(message: dict) -> bool:
    output = message.get('output')
    if not isinstance(output, list):
        return False
    return any(isinstance(item, dict) and item.get('type') == 'function_call_output' for item in output)


def _has_reasoning(message: dict) -> bool:
    output = message.get('output')
    if not isinstance(output, list):
        return False
    return any(isinstance(item, dict) and item.get('type') == 'reasoning' for item in output)


def _strip_old_details(
    messages: list[dict],
    keep_recent_reasoning: int = 3,
    keep_recent_tool_calls: int = 5,
    keep_call_ids: set[str] | None = None,
) -> list[dict]:
    """Drop expensive reasoning and tool details from all but the most recent few.

    A long agent turn accumulates a lot of hidden thinking and verbose tool
    output. Those are the biggest contributors to the context size and the
    least useful to keep, so:

    - reasoning/thought is kept only for the last ``keep_recent_reasoning``
      assistant messages that have any
    - tool call details (the call AND its result) are kept only for the last
      ``keep_recent_tool_calls`` calls

    Both the call and its result are removed together: leaving an assistant
    message with a tool call but no matching tool result is a protocol error.

    ``keep_call_ids`` names calls that are never stripped together with their
    results - a tool-loop checkpoint is anchored to such a call.
    """
    keep_call_ids = keep_call_ids or set()
    if keep_recent_reasoning <= 0 and keep_recent_tool_calls <= 0:
        return messages

    reasoning_idx = [idx for idx, m in enumerate(messages) if m.get('role') == 'assistant' and _has_reasoning(m)]
    keep_reasoning_from = reasoning_idx[-keep_recent_reasoning] if len(reasoning_idx) > keep_recent_reasoning else -1

    call_order: list[tuple[int, str]] = []
    for idx, message in enumerate(messages):
        output = message.get('output')
        if not isinstance(output, list):
            continue
        for item in output:
            if isinstance(item, dict) and item.get('type') == 'function_call':
                call_id = item.get('call_id') or item.get('id')
                if call_id:
                    call_order.append((idx, call_id))
    keep_calls_from = (
        call_order[-keep_recent_tool_calls][1]
        if len(call_order) > keep_recent_tool_calls and keep_recent_tool_calls > 0
        else None
    )

    result: list[dict] = []
    for idx, message in enumerate(messages):
        output = message.get('output')
        if not isinstance(output, list) or not output:
            result.append(message)
            continue

        new_output = []
        changed = False
        for item in output:
            if not isinstance(item, dict):
                new_output.append(item)
                continue
            item_type = item.get('type')
            if item_type == 'reasoning' and idx < keep_reasoning_from:
                changed = True
                continue
            if item_type in ('function_call', 'function_call_output') and keep_calls_from is not None:
                call_id = item.get('call_id') or item.get('id')
                if (
                    call_id
                    and call_id != keep_calls_from
                    and call_id not in keep_call_ids
                    and _is_old_call(call_id, call_order, keep_calls_from)
                ):
                    changed = True
                    continue
            new_output.append(item)

        result.append({**message, 'output': new_output} if changed else message)

    return result


def _is_old_call(call_id: str, call_order: list[tuple[int, str]], keep_calls_from: str) -> bool:
    """True when the call sits before the newest kept call in the chain."""
    ids = [cid for _, cid in call_order]
    try:
        keep_index = ids.index(keep_calls_from)
        this_index = ids.index(call_id)
    except ValueError:
        return False
    return this_index < keep_index


def _enforce_context_budget(
    messages: list[dict],
    system_prompt: str,
    summary: str | None,
    threshold: int,
    keep_call_ids: set[str] | None = None,
) -> tuple[list[dict], int]:
    """Trim the retained window until the context fits the budget.

    Compaction can still leave the context over the limit - the retained
    messages alone may be bigger than the budget. Rather than shipping an
    over-budget request (which the provider rejects), the expensive parts
    are dropped progressively:

    1. all reasoning and tool details
    2. then the oldest retained messages, one at a time

    ``keep_call_ids`` protects the call a tool-loop checkpoint is anchored to
    from step 1 (and step 2 never drops the first retained message).
    Returns the trimmed messages and how many were dropped.
    """
    if threshold <= 0:
        return messages, 0

    def _size(msgs: list[dict]) -> int:
        tokens, _ = _estimate_context_tokens(msgs, system_prompt, summary)
        return tokens

    result = list(messages)
    dropped = 0

    if _size(result) > threshold:
        stripped = _strip_old_details(result, 0, 0, keep_call_ids=keep_call_ids)
        if _size(stripped) < _size(result):
            result = stripped

    while len(result) > 2 and _size(result) > threshold:
        result = result[1:]
        dropped += 1

    if dropped:
        log.warning(
            'Dropped %d retained message(s) to fit the context budget (~%d tokens > threshold %d).',
            dropped,
            _size(result),
            threshold,
        )
    return result, dropped


def _fit_messages_to_model_window(
    messages: list[dict],
    recent_messages: list[dict],
    model_window: int | None,
) -> list[dict]:
    """Trim the oldest compacted messages so the summary prompt fits the model.

    The summariser is frequently a smaller model than the chatting one (that
    is the usual reason to pick a dedicated one). When the history does not
    fit the summariser's window the summary call fails, the failure is
    swallowed, and the full history is sent anyway - the exact overflow
    compaction exists to prevent. Dropping the oldest compacted messages (the
    previous summary still carries that ground forward) keeps the summary
    call inside the model.

    Returns the messages unchanged when the window is unknown or the prompt
    already fits.
    """
    if not model_window or model_window <= 0 or not messages:
        return messages

    budget = int(model_window * 0.8)
    fixed = _estimate_messages_tokens(recent_messages)

    trimmed = list(messages)
    while len(trimmed) > 1:
        used = fixed + _estimate_messages_tokens(trimmed)
        if used <= budget:
            break
        trimmed = trimmed[1:]

    if len(trimmed) != len(messages):
        log.warning(
            'Trimmed %d message(s) from the compaction input to fit the summarisation model window (%d tokens).',
            len(messages) - len(trimmed),
            model_window,
        )
    return trimmed


async def _generate_summary(
    request,
    form_data: dict | None,
    user,
    model_id: str,
    models: dict,
    compacted: list[dict],
    messages: list[dict],
    summary: str | None,
    summary_prompt_template: str,
    bypass_system_prompt: bool = False,
) -> str:
    from open_webui.utils.chat import generate_chat_completion
    from open_webui.utils.models import add_tether_model

    models = await add_tether_model(request, user, model_id, models)

    task_config = await Config.get_many(
        'task.model.params',
        'chat.context_compaction.model',
    )
    context_compaction_model = task_config.get('chat.context_compaction.model')
    task_model_id = context_compaction_model if context_compaction_model in models else model_id
    if task_model_id not in models:
        raise ValueError('No available model for context compaction')
    if context_compaction_model and context_compaction_model not in models:
        # Silently falling back to the chatting model means the summarisation
        # runs on a big (and expensive) model - and on one that may not even
        # be able to hold the history. Say so.
        log.warning(
            'Context compaction model %r is not available; falling back to the chat model %r.',
            context_compaction_model,
            model_id,
        )

    summary_prompt_template = summary_prompt_template.strip() or DEFAULT_CONTEXT_COMPACTION_PROMPT

    # Fork: the summariser may be a much smaller model than the chatting one
    # (that is the usual reason to pick a dedicated one). If the history does
    # not fit ITS window the summary call fails, the failure is swallowed and
    # the full history is sent anyway - so trim the oldest compacted messages
    # until the prompt fits.
    compacted = _fit_messages_to_model_window(
        compacted,
        messages,
        _model_context_window({'model': models.get(task_model_id) or {}}),
    )

    boundary_prefix = _message_prefix(messages[0])
    has_unique_prefix = (
        boundary_prefix and sum(_message_prefix(message) == boundary_prefix for message in [*compacted, *messages]) == 1
    )
    # The text-only prompt formatter otherwise omits tool names and arguments.
    compacted, messages = list(compacted), list(messages)
    for group in (compacted, messages):
        for idx, message in enumerate(group):
            # Saved replies keep their tool calls as output items.
            tool_calls = message.get('tool_calls') or [
                call for m in convert_output_to_messages(message.get('output')) for call in m.get('tool_calls', [])
            ]
            if tool_calls:
                group[idx] = {
                    **message,
                    'content': f'{get_content_from_message(message) or ""}\n[TOOL CALLS] {JSONCodec.dumps(tool_calls)}',
                }

    async def render_prompt(template: str) -> str:
        all_messages = [*compacted, *messages]
        prompt = replace_prompt_variable(template, get_last_user_message(all_messages) or '')
        prompt = replace_messages_variable(prompt, all_messages)
        prompt = replace_messages_variable(prompt, compacted, 'COMPACTED_MESSAGES')
        prompt = replace_messages_variable(prompt, messages, 'RECENT_MESSAGES')
        prompt = prompt_variables_template(prompt, {'{{PREVIOUS_SUMMARY}}': summary or ''})
        return await prompt_template(prompt, user)

    task_model_params = task_config.get('task.model.params') or {}
    if not isinstance(task_model_params, dict):
        task_model_params = {}
    task_model_params = {key: value for key, value in task_model_params.items() if value is not None and value != ''}

    metadata = {
        **(request.state.metadata if hasattr(request.state, 'metadata') else {}),
        'task': 'context_compaction',
    }

    # Replaying the chat request unchanged lets the provider read the history from its prompt cache.
    # A repeated or transformed boundary cannot safely identify the history to discard.
    if (
        form_data
        and task_model_id == model_id
        and has_unique_prefix
        and sum(_message_prefix(message) == boundary_prefix for message in form_data['messages']) == 1
    ):
        prompt = await render_prompt(
            prompt_variables_template(
                summary_prompt_template,
                {
                    '{{COMPACTED_MESSAGES}}': (
                        'Every non-system message above before (excluding) the message beginning with '
                        f'"{boundary_prefix}".'
                    ),
                    '{{RECENT_MESSAGES}}': (
                        f'The message above beginning with "{boundary_prefix}" and every message after it.'
                    ),
                },
            )
        )
        payload = {
            'model': task_model_id,
            'messages': [*copy.deepcopy(form_data['messages']), {'role': 'user', 'content': prompt}],
            'stream': False,
            'metadata': metadata,
        }
        if form_data.get('tools'):
            payload['tools'] = copy.deepcopy(form_data['tools'])
        try:
            response = await generate_chat_completion(
                request,
                form_data=apply_params_to_form_data(payload, models[task_model_id], task_model_params),
                user=user,
                bypass_system_prompt=bypass_system_prompt,
            )
        except Exception:
            response = None
        text = _response_text(response).strip()
        if text:
            return text

    prompt = await render_prompt(summary_prompt_template)
    payload = {
        'model': task_model_id,
        'messages': [{'role': 'user', 'content': prompt}],
        'stream': False,
        'metadata': metadata,
    }

    payload = apply_params_to_form_data(payload, models[task_model_id], task_model_params)
    response = await generate_chat_completion(request, form_data=payload, user=user)
    text = _response_text(response).strip()
    if text:
        return text

    # The summariser came back empty. Rather than fail (which would send the
    # full, uncompacted history and overflow the model), fall back to a crude
    # digest - but say so, because a digest is a much weaker summary and the
    # admin should know that is what the model is working from.
    log.warning(
        'The context compaction model %r returned an empty summary; falling back to a truncated digest.',
        task_model_id,
    )
    parts = [summary] if summary else []
    for message in compacted:
        content = get_content_from_message(message)
        if content:
            parts.append(f'- {message.get("role", "unknown")}: {content[:500]}')
    return '\n'.join(parts)[:4000]


def _message_prefix(message: dict) -> str:
    content = get_content_from_message(message) or ' '.join(
        f'{tool_call["function"]["name"]}({tool_call["function"]["arguments"]})'
        for tool_call in message.get('tool_calls') or []
    )
    return content.strip()[:200]


def _response_text(response: Any) -> str:
    if isinstance(response, list) and len(response) == 1:
        response = response[0]

    if isinstance(response, JSONResponse):
        try:
            response = JSONCodec.loads(response.body.decode('utf-8', 'replace'))
        except Exception:
            return ''

    if not isinstance(response, dict):
        return ''

    choices = response.get('choices') or []
    if choices:
        message = choices[0].get('message') or {}
        if message.get('tool_calls'):
            return ''
        return message.get('content') or message.get('reasoning_content') or ''

    parts = []
    for item in response.get('output') or []:
        for content in item.get('content') or []:
            if isinstance(content, dict):
                parts.append(content.get('text') or content.get('content') or '')
    return '\n'.join(part for part in parts if part)


def _estimate_messages_tokens(messages: list[dict]) -> int:
    total = 0
    for message in messages:
        total += 4
        content = message.get('content')
        if isinstance(content, list):
            for item in content:
                if not isinstance(item, dict):
                    total += _estimate_tokens(item)
                elif item.get('type') in {'image', 'image_url'}:
                    total += 1000
                else:
                    total += _estimate_tokens(item.get('text') or item.get('content') or item)
        else:
            total += _estimate_tokens(content)

        total += _estimate_tokens(message.get('output'))
        total += _estimate_tokens(message.get('tool_calls'))
        files = message.get('files')
        if files:
            # Inline data is not part of the file tags sent to the model.
            total += _estimate_tokens(BASE64_DATA_URI_RE.sub('', JSONCodec.dumps(files, ensure_ascii=False)))
    return total


def _get_tiktoken_encoder():
    """
    Lazily load and cache the cl100k_base tiktoken encoder.

    Returns None if tiktoken is unavailable or fails to load (caller falls
    back to char-based heuristic).
    """
    global _TIKTOKEN_ENC, _TIKTOKEN_AVAILABLE
    if _TIKTOKEN_AVAILABLE is False:
        return None
    if _TIKTOKEN_ENC is not None:
        return _TIKTOKEN_ENC
    try:
        import tiktoken

        _TIKTOKEN_ENC = tiktoken.get_encoding('cl100k_base')
        _TIKTOKEN_AVAILABLE = True
        return _TIKTOKEN_ENC
    except Exception as e:
        log.warning(f'tiktoken unavailable, falling back to char-based token estimate: {e}')
        _TIKTOKEN_AVAILABLE = False
        return None


def _estimate_tokens(value: Any) -> int:
    """
    Estimate token count for a value using tiktoken (cl100k_base encoding)
    when available, falling back to len(str(value))//4 when not.
    """
    if value is None:
        return 0

    if not isinstance(value, str):
        try:
            value = JSONCodec.dumps(value, ensure_ascii=False)
        except Exception:
            value = str(value)

    if not value:
        return 0

    enc = _get_tiktoken_encoder()
    if enc is not None:
        try:
            return len(enc.encode(value, disallowed_special=()))
        except Exception:
            # encode failure on unusual content — fall through to heuristic
            pass
    return max(1, len(value) // 4)
