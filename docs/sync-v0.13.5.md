# Upstream sync report — v0.13.2 → v0.13.5

Fork: `lewismacnow/open-webui`, branch `feat/new_features`.
Upstream: `open-webui/open-webui` **v0.13.5** (`926f826ea`).
Previous merge point: upstream v0.13.2 (`b7a005e5a`).

|                                        |                          |
| -------------------------------------- | ------------------------ |
| Upstream commits merged                | 709                      |
| Upstream files changed                 | 907 (+130,450 / −55,920) |
| Files both sides changed               | 45                       |
| Files with textual conflicts           | 21 (about 110 hunks)     |
| Fork files changed since the last sync | 149                      |

The previous sync's report is `docs/sync-v0.13.2.md`.

---

## 1. What upstream added between v0.13.2 and v0.13.5

Upstream's changelog for these three releases is in `CHANGELOG.md` (117 features added,
138 fixes, 28 changes). The items that matter most for this fork:

**v0.13.5**

- **Security fixes.** Upstream ships a security advisory with 0.13.5 and asks deployments to
  update promptly.
- **Chat messages are stored as rows.** History moves out of the chat JSON into a
  `chat_message` table (migration `5e7a2c9d4b13`), which also makes long chats much faster to
  send and open.
- **Folder workspaces, project instructions and skills** (`AGENTS.md` / `CLAUDE.md`), and
  resumable work from the home page.
- **Automatic model selection** ("routers" — Arena models become routers).
- **Citations beside the chat**, conversation-wide citation numbering, and opening a PDF to
  the cited page.
- **Machines** replace "terminals": SSH connections, machine templates, server-as-machine.
- **Recurring tasks that continue a conversation**, webhooks that start automations, shared
  automations, and a cap on simultaneous automation runs.
- **Audit log details** and choosing which requests to audit.
- **Notes in folders, note tags and search, sidebar chat filters.**
- **Limits on tool output** (`TOOL_OUTPUT_MAX_CHARS`), tool discovery on demand, and a
  whole-document read cutoff (`RAG_FULL_CONTEXT_CHAR_THRESHOLD`).
- **Reorganized admin settings** (Integrations, Images & Videos), audio and screen capture,
  ComfyUI video generation, a user directory tool, and the themeable `base-*` colour scale.

**v0.13.4**

- Context-compaction fixes (summary kept through a compaction between tool calls, manual
  compaction after a failed reply), fewer repeated context lists.
- Tool-call fixes: turns without text, final answers on vLLM, Ollama proxy tool calls,
  timed-out tool calls explained.
- MCP fixes: reconnect after a drop, tool lists over 1 MB, OAuth with HS256 tokens and
  rotating tokens.
- Sign-in kept during provider outages, busy servers with session sharing, uploads during
  knowledge syncs.

**v0.13.3**

- 13 fixes and 3 additions.

All of it is in this merge.

---

## 2. How the conflicts were managed

The rule, as for the previous sync: **take upstream's structure as the base and re-apply the
fork's behaviour on top of it.** Resolving by keeping both sides is what produced the
`pop from empty list` bug and the duplicated endpoint in the v0.13.2 sync, so it was not used.
Where the two could not both stand, the fork's behaviour was kept and adapted to upstream's
new mechanism; each such case is listed in §3.

Every resolution was checked afterwards for dropped code: for each file both sides changed,
every line the fork added since v0.13.2 and every line upstream added was looked for in the
result. The only lines not carried over are the ones named in this report.

### 2.1 Backend

| File                          | Hunks | Resolution                                                                                                                                                                                                                                                                                                                                                                          |
| ----------------------------- | ----- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `utils/middleware.py`         | 6     | Upstream's compaction call sites (`split_messages` / `compact_messages`) kept, with the fork's transient-retry wrapper around the tool-call continuation. The fork's API Tools block is kept and the non-streaming API Tools path ("Path C") is kept in front of upstream's usage logging. The tool-loop checkpoint now uses upstream's in-place progress item.                     |
| `utils/context_compaction.py` | 8     | Rebuilt on upstream's v0.13.5 file. See §2.3.                                                                                                                                                                                                                                                                                                                                       |
| `routers/openai.py`           | 5     | The fork's failover resolver, capacity queue, provider-error decoding and tracked stream are kept. Upstream's new Tether path (the user's own model through the desktop app) is added as a single candidate that bypasses the resolver and the queue, and the relay is threaded through to the request. Upstream's strip of `reasoning_items` moved onto the per-candidate payload. |
| `routers/chats.py`            | 3     | Union of both sides' config keys and form fields. The context-usage call keeps the fork's three-argument form and gains upstream's `task_ids` block.                                                                                                                                                                                                                                |
| `routers/configs.py`          | 1     | See §3.                                                                                                                                                                                                                                                                                                                                                                             |
| `utils/tools.py`              | 4     | The fork's API Tools category allowlist gate is kept on every builtin tool category, and applied to upstream's expanded skills suite (`read_skill_file`, `grep_skill_files`, `update_skill_files`, `create_skill`). The fork's cache-merge fix follows upstream's rename to `MACHINES`.                                                                                             |
| `routers/retrieval.py`        | 2     | Upstream's batched embedding loop, embedding the fork's metadata-header text. See §4.                                                                                                                                                                                                                                                                                               |
| `utils/misc.py`               | 1     | Both sides: the fork's `_answer_unanswered_tool_calls`, upstream's `get_tool_results` / `get_last_tool_result`.                                                                                                                                                                                                                                                                     |
| `main.py`                     | 1     | The fork's API Tools 500 responses are kept on the chat routes. See §3.                                                                                                                                                                                                                                                                                                             |
| `config.py`                   | 2     | Union of both sides' constants and `DEFAULT_CONFIG` keys.                                                                                                                                                                                                                                                                                                                           |
| `socket/main.py`              | 1     | The fork's `session_id` coercion (which stops a malformed session id from crashing the Redis pool) plus upstream's parent-chat re-pointing for internal chats.                                                                                                                                                                                                                      |

### 2.2 Frontend

| File                                                | Hunks | Resolution                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| --------------------------------------------------- | ----- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `workspace/Models/ModelEditor.svelte`               | 51    | Upstream's v0.13.5 component as the base, with all nine fork items ported on: the failover chain picker and its save path (the first chain entry mirrored into `base_model_id`), the per-model snippet count and its per-knowledge-base override, the base-model rules (a model is its own base; routers, direct and hidden models excluded; a base model is not required when a chain exists), the snippet input, and the load migration. |
| `workspace/Tools/ToolkitEditor.svelte`              | 13    | Upstream's v0.13.5 component plus the fork's Tool Generator button and modal.                                                                                                                                                                                                                                                                                                                                                              |
| `workspace/Models.svelte`                           | 3     | Upstream's layout plus the fork's "Base model" chip and the "Global failover chain" description fallback.                                                                                                                                                                                                                                                                                                                                  |
| `admin/Settings/Interface.svelte`                   | 3     | Upstream's unsaved-changes tracking, with labels added for the fork's ten chat-config keys. The fork's count fields are kept and upstream's retention-percentage field is not shown.                                                                                                                                                                                                                                                       |
| `admin/Settings/Documents.svelte`                   | 1     | Upstream's config snapshot plus the fork's Vision RAG settings.                                                                                                                                                                                                                                                                                                                                                                            |
| `admin/Settings/Models.svelte`                      | 1     | Both imports: the fork's per-base-model failover editor and upstream's router panel.                                                                                                                                                                                                                                                                                                                                                       |
| `chat/SettingsModal.svelte`                         | 1     | The fork's eight admin pages are kept.                                                                                                                                                                                                                                                                                                                                                                                                     |
| `workspace/Knowledge/KnowledgeBase/EntryRow.svelte` | 1     | The fork's "Ignored" and embedding-status badges, on upstream's colour tokens.                                                                                                                                                                                                                                                                                                                                                             |
| `stores/index.ts`                                   | 1     | Upstream's model types (`router`, `machine`, `terminal`) plus the fork's `preset` flag.                                                                                                                                                                                                                                                                                                                                                    |
| `workspace/models/edit/+page.svelte`                | 1     | The fork's page body, modernised to upstream's conventions so that it still passes the base-model-vs-wrapper flag.                                                                                                                                                                                                                                                                                                                         |

### 2.3 Context compaction

Upstream split compaction into `split_messages()` (decide) and `compact_messages()` (summarise)
and changed its token estimate to count from the latest reply that reports usage — the same
idea as the fork's stale-usage fix. The module was rebuilt on upstream's file:

- **Kept from the fork**: count-based retention (`keep_recent_messages`,
  `keep_recent_reasoning`, `keep_recent_tool_calls`), the context-window-ratio threshold, the
  token cap, budget enforcement (an over-budget history with nothing older to summarise is
  trimmed rather than sent oversized, and the retained window is trimmed after compaction),
  summariser-window fitting, the tiktoken estimator, the "did not reduce the context"
  diagnostics, and the user-turn-aligned boundary.
- **Taken from upstream**: the two-function structure, the checkpoint logic for tool loops,
  the summary-replay fixes, `compact_chat_branch` skipping empty replies, and the usage-based
  estimate (which now also counts tool results that arrived after the provider's report).
- **Enhanced**: when a tool loop has no earlier user turn to cut at, the boundary now falls
  between tool-call batches (upstream's rule), so a long agent turn can be compacted mid-turn.
  The call the retained window starts from is never stripped, because the checkpoint anchors
  to it.

### 2.4 Migrations

Upstream added four revisions: `c4e1a7d93b20` (terminal grants → machine), `b7d4f1a2c960`
(resource tags), `d2f86c0b41ae` (folder view state) and `5e7a2c9d4b13` (chat history →
`chat_message` rows). The fork's head was `kb06mergeheads`. A topology-only revision,
`kb07mergeheads`, joins them into a single head.

`5e7a2c9d4b13` rewrites existing chat histories. **Back up the database before upgrading.**

---

## 3. Deliberately not kept

Each of these is upstream code that existed at v0.13.2 and that upstream removed or replaced
in v0.13.5. None is a fork feature.

| What                                                             | Where                                       | Why                                                                                                                                                                                                 |
| ---------------------------------------------------------------- | ------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| The three `/terminal_servers/{policy,lifecycle,refresh}` proxies | `routers/configs.py`                        | Upstream moved the functionality to `routers/machines.py` and `routers/templates.py`, renamed the setter to `set_machines`, and the frontend already calls `/configs/machines`. No caller remained. |
| `_set_direct_model` (the client-supplied `model_item` path)      | `main.py`                                   | Upstream removed its only call sites. Nothing in the backend or frontend uses it.                                                                                                                   |
| The `terminalId` setting on a model                              | `utils/middleware.py`, `ModelEditor.svelte` | Terminals are machines now. The fork's API-machine setting reads `meta.machineId`, with `meta.terminalId` accepted as a legacy fallback.                                                            |
| The Evaluations admin page reference                             | `chat/SettingsModal.svelte`                 | Upstream removed the page.                                                                                                                                                                          |
| Upstream's simpler duplicate SSE and non-SSE branches            | `routers/openai.py`                         | The fork's equivalents are strictly stronger and already handle the same cases.                                                                                                                     |
| The retention-percentage field                                   | `admin/Settings/Interface.svelte`           | The fork's retention is count-based. The backend still accepts the key, so an existing value is not lost.                                                                                           |
| `owned_by: 'arena'`                                              | `stores/index.ts`, two fork pickers         | Upstream renamed Arena models to routers. The fork's pickers now filter on `router`.                                                                                                                |
| `src/lib/components/admin/Settings.svelte`                       | deleted                                     | A fork file with no importers, which imported three components upstream deleted.                                                                                                                    |

---

## 4. Bugs found and fixed during the sync

### 4.1 The embedding worker deleted files

```
WARNING | embedding_worker:_embed_one - Embedding failed for file 8bf51438-... after 3 attempts:
  'types.SimpleNamespace' object has no attribute 'client' - removing the file
```

The worker's stand-in request had no `client` attribute, so `index_file` raised
`AttributeError` before its own `if request.client` guard could run. The worker treated that
as a failed embedding, retried three times, and then **removed the user's file from the
knowledge base**.

- `index_file` reads the client address through a safe helper.
- The worker uses a complete background request (`utils/misc.py:BackgroundRequest`).
- An internal error no longer counts against the attempt budget and the link is marked
  failed; the periodic sweep retries it.
- A file is now removed only for duplicate or empty content. Every other failure keeps the
  file and marks the link failed.

**Open decision:** an image-only PDF that extracts to no text is still removed after three
attempts. Changing that is a one-line edit if you would rather never auto-delete.

### 4.2 The embedding metadata header was discarded

The fork's "content plus metadata" embedding computed the header-prefixed text, but the
batched loop that upstream introduced at v0.13.2 then embedded the plain text instead: every
file was embedded twice and the header never reached the vector store. The loop now embeds
the header-prefixed text once, and stores the content-only text.

### 4.3 The Vision RAG cache would have stopped working

The fork caches each image description on its chat message. That was written into
`chat['history']`, which upstream no longer reads back. It is now written to the message row.

### 4.4 Smaller fixes

- A duplicated `merge_user_ui_settings` in `routers/users.py`, left over from an earlier sync.
- The Vision system-prompt field in Admin → Documents rendered unstyled (`class` instead of
  `className`).
- `RAG_EMBED_METADATA_HEADER=false` was ignored.
- 70 fork strings were missing from the English catalogue and are now present.
- The fork's `ModelEditor` did not save the per-knowledge-base snippet override; it does now.

---

### 4.5 A tool result was flattened to text on the API Tools path

Upstream removed the `direct_tool` parameter of `process_tool_result()` in v0.13.5. The
fork's API Tools stream wrapper still passed it positionally, so every tool result raised
`TypeError` inside a `try/except`: the request still completed, but structured results
(files, embeds, MCP app content) were flattened to plain text and an ERROR traceback was
logged on every tool call. Found by the Docker run; fixed.

### 4.7 A file whose stored bytes are gone

Reported from production after the merge:

```
WARNING | embedding_worker:_embed_one - Embedding failed for file ab4a4dc6-...: Error loading
  /app/backend/data/uploads/ab4a4dc6-..._setting-up-fso-applications.md - requeued ... (max 3)
ERROR   | retrieval:index_file - Error loading /app/backend/data/uploads/...
  (FileNotFoundError, full traceback - three times in five seconds)
```

The file's database row exists but its bytes are no longer in storage. Nothing in the fork
deletes a stored file without also deleting its row, so the bytes went missing outside the
app (a restored database, a storage volume that was not persisted, a file deleted by hand).
The code now deals with it instead of hammering it:

- **A file that already has its extracted text is embedded from that text.** The worker no
  longer insists on re-extracting a file whose text is stored, so missing bytes do not matter
  when the text was extracted before.
- **A file with no text and no bytes is marked failed once**, with the reason and the path.
  No attempt budget is spent, no traceback is logged, the file is kept, and the periodic
  sweep leaves it alone instead of retrying it forever. The knowledge base's "retry" action
  re-queues it once the bytes are back.
- **GitHub sync re-fetches a file that is unchanged but missing from storage**, instead of
  skipping it as unchanged for ever. It would otherwise never be repaired.

The first time this ran on the test database it was confirmed that the bytes were still on
disk; the "missing" reading was the test script looking at a container path from the host.

### 4.8 The metadata enrichment scan could not run at all

Reported from production after the merge:

```
ERROR | POST /api/v1/metadata-suggestions/scan 500
psycopg.errors.UndefinedColumn: column metadata_scan.improve_content does not exist
```

The fork's enrichment feature added five flags to the `metadata_scan` model
(`improve_content`, `update_titles`, `ignore_low_value`, `force`, `include_ignored`) but never
added a migration for them. Every other column of that table has one; these five did not. On a
database created by migrations the columns did not exist, and the first query that selected the
table — `MetadataScans.get_running_scan()` — failed, so the scan endpoint returned 500 for
every request. A database created from the model rather than by migrations happened to have
them, which is why it went unnoticed.

`kb08metadatascanflags` adds them (guarded, with a server default so existing rows get sane
values). `backend/open_webui/test/test_model_migrations.py` now checks that every column the
fork's models declare is created by one of the fork's migrations — it fails on the pre-fix tree.

### 4.9 The metadata enrichment: content loss, no cancellation, and a dead re-embed

Reported after the sync: the enrichment "takes WAAAAAAAYYYYY too long", and cancelling it did
not stop the inference — the GPUs kept burning for minutes afterwards.

**A document the model never saw in full was overwritten.** The prompt carries at most
`CONTENT_EXCERPT_CHARS` (6000) characters, but the model's answer was written over the **whole**
file. For a 12,800-character document the model saw the first 6,000 characters, so the rewrite
was written over all 12,800 — two thirds of the document was dropped. The length guard
(`MIN_CONTENT_RATIO = 0.4`) only caught it because the answer was short enough; a document of
7,500 characters would have lost a third of itself silently.

A body is now only rewritten when the prompt carried the **whole** document. When it did not,
the model is told the document continues past the excerpt and asked for metadata only, and the
preview says the body was left alone. The length guard stays as the second line of defence.

This is also where most of the time went: rewriting a document the model can only partly see
means generating a large body for nothing.

**Cancelling did not stop the inference.** The cancel endpoint flipped the scan's status, but
the worker only checked it _between_ files — the model request in flight ran to completion
(hence the GPUs). The model request now runs as a task that is cancelled when the scan is, so
the provider request is aborted: the connection is dropped, the provider stops generating, and
the scan ends within a second of the cancel. The re-embed is skipped when the scan was
cancelled, so a cancelled scan does not start a full re-parse of the document either.

**The re-embed never ran.** Upstream v0.13.5 moved `ASYNC_VECTOR_DB_CLIENT` to
`retrieval/vector/async_client.py`; the fork still imported it from `retrieval/vector`, so
every re-embed failed with an `ImportError` — the enriched metadata never reached the vectors,
and the fork's embedding worker's file-removal path failed the same way.

The same class of break hit the fork's "grep skill files" tool: upstream replaced
`MATCH_BUDGET_SECONDS` / `build_span_matcher()` with `build_matcher()` and a task-scoped
`match_budget()`, and the fork's helper still imported the old names, so the tool failed on
every call. It is ported to the new API.

A static check now walks every `from open_webui... import NAME` in the backend and reports the
ones that do not resolve — the merge moved several symbols and a fork import that was not
updated fails only at runtime, usually inside a `try/except` that swallows it. It is part of
the test suite.

Verified against a running container with a mock provider:

| check                             | result                                                                                                  |
| --------------------------------- | ------------------------------------------------------------------------------------------------------- |
| short document                    | 1 proposal, content updated, **re-embedded**                                                            |
| 12,814-character document         | body **preserved** (12,814 characters), metadata improved, re-embedded, "not rewriting the body" logged |
| cancel while the model is working | scan ends after **1.0 s** with status `cancelled` (the model call takes 25 s)                           |

### 4.6 `ask_user`

No log was supplied for the reported `ask_user` error, so every path was driven against a
mock model on the merged build:

| Path                                                                   | Result                                                                                                   |
| ---------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------- |
| API Tools, no answers                                                  | question staged as `ask_user_pending`; the response is empty by design                                   |
| API Tools, with `ask_user_answers`                                     | resolved server-side (`{"status":"ok","answers":{"q1":"Blue"}}`) and the answer is fed back to the model |
| API Tools, `ask_user` together with another tool                       | `ask_user` refused with "ask_user must be the only tool call" (upstream's rule), the other tool runs     |
| API Tools, malformed arguments (5 options, no id; double-encoded JSON) | accepted by the fork's lenient validation                                                                |
| Saved chat, `ask_user` alone                                           | staged as a pending question; the turn ends with no error                                                |
| Saved chat, `ask_user` + another tool                                  | as on the API path                                                                                       |

No `ask_user` error was reproduced on the merged build, and the server log stayed clean
throughout. The only error found on these paths was §4.5, which affected every tool on the
API Tools path. If you still see an `ask_user` error after this release, paste the log line
and I will trace it.

---

## 5. Verification

**Static**

- Every backend file parses; `pyflakes` reports no undefined names.
- No duplicate top-level definitions (one pre-existing duplicate removed, §4.4).
- Every `app.state` name referenced anywhere is assigned somewhere.
- Every call in the fork's code matches its definition after upstream's signature changes
  (an automated scan; the one mismatch it found is §4.5).
- Dropped-code audit: for each of the 45 files both sides changed, every line the fork added
  since v0.13.2 and every line upstream added was looked for in the result. The only lines
  not carried over are the ones named in §3 and the restructured compaction module (§2.3).

**Tests**: 110 pass.

- 103 on the host: failover resolution and queue, provider error decoding, tool-call
  dispatch, tool continuation, context compaction, embedding worker request.
- 7 in the image (the failover-queue endpoint tests), which need `mcp` 2.3.0.

**Frontend**

- Production build passes.
- Type-check compared file by file against a checkout of upstream v0.13.5: 74 more errors
  than upstream, all on the fork's own lines or in fork-only files (the Tool Generator
  modal, the fork's admin pages, the provider badge). None is attributable to a conflict
  resolution.

**Docker: upgrade from a v0.13.2-fork database**

A v0.13.2-fork database at `kb06mergeheads` was populated through the v0.13.2 image's own
API (five chats, 32 messages, including a tool-call message with reasoning, call, result and
text items, a usage block on every reply, and a compaction summary), then opened with the
new image.

- All five migrations ran; the log records "moved the messages of 5 chats into
  chat_message"; head is `kb07mergeheads`; no traceback.
- 32 messages before, 32 rows after, every chat with its full count.
- Through the API, every message has the same role and content as before; the tool-call
  message keeps all four output items; usage blocks and the summary survive.
- The old admin signs in; the chat list, each chat's history and the admin frontend respond.
- A new saved chat with a tool call persists `function_call`, `function_call_output` and the
  final text.

**Docker: the fork's features on the new build**

| Check                                                                                                                | Result                                                                                                 |
| -------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------ |
| Stateless request, plain reply                                                                                       | 200, content returned                                                                                  |
| Stateless API Tools, tool call                                                                                       | tool executes, `x_open_webui.tools_used` reports success, final answer returned                        |
| Provider 500 with no Content-Type                                                                                    | readable, structured error                                                                             |
| `ask_user`, six paths                                                                                                | §4.6                                                                                                   |
| Knowledge-base upload through the durable embedding worker                                                           | indexed; link `completed`, 0 attempts, no error                                                        |
| `metadata_scan` without the five flag columns                                                                        | the migration adds them; the scan endpoint returns 200 and the scan runs                               |
| Bytes deleted, extracted text kept, chunks removed                                                                   | re-embedded from the stored text; `completed`, no error                                                |
| Bytes deleted, no extracted text                                                                                     | one attempt, two WARNING lines naming the path, no traceback; link `failed`, attempts 0, file row kept |
| Periodic sweep with a missing-file link (15 s sweep, 75 s)                                                           | never re-queued; the manual retry re-queues it and it fails once more                                  |
| Fork endpoints (`/configs/api-tools`, `/configs/base-model-context-windows`, `/configs/rag/vision`, `/chats/config`) | all 200; the fork's compaction and pruning keys are present                                            |

---

## 6. Known follow-ups

- Upstream's `ModelEditor` saves access grants immediately through a dedicated endpoint
  instead of in the model payload. The fork now does the same.
- The Tool Generator button moved from its own column on the name row into the editor's
  top-right toolbar.
- The fork's note-files injection remains not restored (see `docs/sync-v0.13.2.md` §9.3).
- Set the real context window per model; the 256K default compacts far too early for
  1M-context models.
