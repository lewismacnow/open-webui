from __future__ import annotations

import logging
import re
from typing import Any, Literal, Optional

import aiohttp
from fastapi import APIRouter, Depends, HTTPException, Request
from mcp.shared.auth import OAuthMetadata
from open_webui.config import BannerModel
from open_webui.env import AIOHTTP_CLIENT_SESSION_SSL, AIOHTTP_CLIENT_TIMEOUT, ENABLE_TOOL_SERVERS
from open_webui.events import EVENTS, publish_event
from open_webui.models.config import Config
from open_webui.models.models import Models
from open_webui.models.oauth_sessions import OAuthSessions
from open_webui.utils.auth import get_admin_user, get_verified_user
from open_webui.utils.failover import DEFAULT_QUEUE_FULL_MESSAGE, MIN_POLL_INTERVAL_SECONDS
from open_webui.utils.headers import bearer_auth_header, get_custom_headers
from open_webui.utils.machines import MANAGED_SCHEMES
from open_webui.utils.mcp.client import MCPClient
from open_webui.utils.oauth import (
    OAUTH_MAX_FIELD_SIZE,
    OAuthClientInformationFull,
    apply_connection_oauth_options,
    decrypt_data,
    encrypt_data,
    get_discovery_urls,
    get_oauth_client_info_with_dynamic_client_registration,
    get_oauth_client_info_with_static_credentials,
    recover_oauth_client_metadata,
    resolve_oauth_client_info,
)
from open_webui.utils.tool_search import ToolSearchError, validate_decisions_config
from open_webui.utils.tools import (
    get_tool_server_data,
    get_tool_server_url,
    set_machines,
    set_tool_servers,
)
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator

router = APIRouter()

log = logging.getLogger(__name__)

CONNECTIONS_CONFIG_KEYS = {
    'ENABLE_BASE_MODELS_CACHE': 'models.base_models_cache',
}
CODE_EXECUTION_CONFIG_KEYS = {
    'ENABLE_CODE_EXECUTION': 'code_execution.enable',
    'CODE_EXECUTION_ENGINE': 'code_execution.engine',
    'CODE_EXECUTION_JUPYTER_URL': 'code_execution.jupyter.url',
    'CODE_EXECUTION_JUPYTER_AUTH': 'code_execution.jupyter.auth',
    'CODE_EXECUTION_JUPYTER_AUTH_TOKEN': 'code_execution.jupyter.auth_token',
    'CODE_EXECUTION_JUPYTER_AUTH_PASSWORD': 'code_execution.jupyter.auth_password',
    'CODE_EXECUTION_JUPYTER_TIMEOUT': 'code_execution.jupyter.timeout',
    'ENABLE_CODE_INTERPRETER': 'code_interpreter.enable',
    'CODE_INTERPRETER_ENGINE': 'code_interpreter.engine',
    'CODE_INTERPRETER_PROMPT_TEMPLATE': 'code_interpreter.prompt_template',
    'CODE_INTERPRETER_JUPYTER_URL': 'code_interpreter.jupyter.url',
    'CODE_INTERPRETER_JUPYTER_AUTH': 'code_interpreter.jupyter.auth',
    'CODE_INTERPRETER_JUPYTER_AUTH_TOKEN': 'code_interpreter.jupyter.auth_token',
    'CODE_INTERPRETER_JUPYTER_AUTH_PASSWORD': 'code_interpreter.jupyter.auth_password',
    'CODE_INTERPRETER_JUPYTER_TIMEOUT': 'code_interpreter.jupyter.timeout',
}
MODELS_CONFIG_KEYS = {
    'DEFAULT_MODELS': 'ui.default_models',
    'DEFAULT_PINNED_MODELS': 'ui.default_pinned_models',
    'MODEL_ORDER_LIST': 'ui.model_order_list',
    'DEFAULT_MODEL_METADATA': 'models.default_metadata',
    'DEFAULT_MODEL_PARAMS': 'models.default_params',
}
SUBAGENTS_CONFIG_KEYS = {
    'ENABLE_SUBAGENTS': 'subagents.enable',
    'SUBAGENTS_MAX_CONCURRENT': 'subagents.max_concurrent',
    'SUBAGENTS_MAX_ASYNC': 'subagents.max_async',
    'SUBAGENTS_MAX_ITERATIONS': 'subagents.max_iterations',
    'SUBAGENTS_MAX_OUTPUT': 'subagents.max_output',
    'SUBAGENTS_SYSTEM_PROMPT': 'subagents.system_prompt',
}
ROUTER_MODELS_CONFIG_KEYS = {
    'ROUTER_MODELS': 'router.models',
}


async def get_config_values(key_map: dict[str, str]) -> dict:
    values = await Config.get_many(*key_map.values())
    return {field: values[storage_key] for field, storage_key in key_map.items() if storage_key in values}


def config_updates(data: dict, key_map: dict[str, str]) -> dict:
    return {key_map[field]: value for field, value in data.items() if field in key_map}


# Import Config
# Let what we prepare in quiet hold when the world grows loud,
# and let those who depend on it find steadiness through change.


class ImportConfigForm(BaseModel):
    config: dict


@router.post('/import', response_model=dict)
async def import_config(request: Request, form_data: ImportConfigForm, user=Depends(get_admin_user)):
    from open_webui.utils.mfa import update_mfa_config

    await update_mfa_config(request, form_data.config)
    if 'tool_server.connections' in form_data.config:
        await set_tool_servers(request)
    if 'machines.connections' in form_data.config:
        await set_machines(request)
    await publish_event(
        request,
        EVENTS.CONFIG_IMPORTED,
        actor=user,
        subject_id='import',
        data={'keys': list(form_data.config.keys())},
    )
    return await Config.get_all()


# Export Config


@router.get('/export', response_model=dict)
async def export_config(user=Depends(get_admin_user)):
    return await Config.get_all()


@router.get('/namespace/{namespace}', response_model=dict)
async def get_config_namespace(namespace: str, user=Depends(get_admin_user)):
    return await Config.get_namespace(namespace)


############################
# Tools Config
############################


class ToolsConfigForm(BaseModel):
    """Admin-configurable knobs for the built-in knowledge tools
    (grep / view / exec). Values are stored under the ``tools.*`` DB
    config namespace and consumed by ``utils/knowledge_fs.py`` at call
    time, so changes take effect without a backend restart.
    """

    # grep_knowledge_files + view_file + kb_exec — soft limit on per-call
    # regex matching time. Default 5.0s (was hardcoded at 2.0; the user hit
    # that on a 60+-alternation pattern against a ServiceNow KB).
    match_budget_seconds: float = 5.0
    # Safety net for catastrophic backtracking (regex engine guard).
    max_regex_quantifier_count: int = 2_000
    max_regex_quantifier_expansion: int = 100_000
    # grep_knowledge_files — cap the total output characters returned.
    kb_exec_max_output_chars: int = 30_000
    # grep_knowledge_files — cap the number of files scanned per call.
    kb_exec_max_grep_files: int = 200
    # grep_knowledge_files — cap matches per file.
    knowledge_grep_max_matches: int = 50
    # view_file — absolute cap on chars per file (across pagination).
    view_file_max_chars: int = 100_000
    # view_file — default chars returned when offset=0.
    view_file_default_max_chars: int = 10_000


@router.get('/tools', response_model=ToolsConfigForm)
async def get_tools_config(request: Request, user=Depends(get_admin_user)):
    stored = await Config.get_many(
        'tools.match_budget_seconds',
        'tools.max_regex_quantifier_count',
        'tools.max_regex_quantifier_expansion',
        'tools.kb_exec_max_output_chars',
        'tools.kb_exec_max_grep_files',
        'tools.knowledge_grep_max_matches',
        'tools.view_file_max_chars',
        'tools.view_file_default_max_chars',
    )
    return ToolsConfigForm(
        match_budget_seconds=stored.get('tools.match_budget_seconds', 5.0),
        max_regex_quantifier_count=stored.get('tools.max_regex_quantifier_count', 2_000),
        max_regex_quantifier_expansion=stored.get('tools.max_regex_quantifier_expansion', 100_000),
        kb_exec_max_output_chars=stored.get('tools.kb_exec_max_output_chars', 30_000),
        kb_exec_max_grep_files=stored.get('tools.kb_exec_max_grep_files', 200),
        knowledge_grep_max_matches=stored.get('tools.knowledge_grep_max_matches', 50),
        view_file_max_chars=stored.get('tools.view_file_max_chars', 100_000),
        view_file_default_max_chars=stored.get('tools.view_file_default_max_chars', 10_000),
    )


@router.post('/tools', response_model=ToolsConfigForm)
async def set_tools_config(
    request: Request,
    form_data: ToolsConfigForm,
    user=Depends(get_admin_user),
):
    """Persist the admin knobs. Empty / zero / negative values fall back to
    the framework default (defined on ``ToolsConfigForm``).
    """
    cleaned = {
        'tools.match_budget_seconds': max(0.1, float(form_data.match_budget_seconds)),
        'tools.max_regex_quantifier_count': max(100, int(form_data.max_regex_quantifier_count)),
        'tools.max_regex_quantifier_expansion': max(100, int(form_data.max_regex_quantifier_expansion)),
        'tools.kb_exec_max_output_chars': max(1_000, int(form_data.kb_exec_max_output_chars)),
        'tools.kb_exec_max_grep_files': max(1, int(form_data.kb_exec_max_grep_files)),
        'tools.knowledge_grep_max_matches': max(1, int(form_data.knowledge_grep_max_matches)),
        'tools.view_file_max_chars': max(1_000, int(form_data.view_file_max_chars)),
        'tools.view_file_default_max_chars': max(100, int(form_data.view_file_default_max_chars)),
    }
    await Config.upsert(cleaned)
    # Refresh the in-process cache so the running process picks up the new
    # values without a restart. The cache is read on every regex build
    # (knowledge_fs.py:_match_budget_seconds et al.).
    try:
        from open_webui.tools.knowledge_fs import set_tools_config_value

        set_tools_config_value('tools.match_budget_seconds', cleaned['tools.match_budget_seconds'])
        set_tools_config_value('tools.max_regex_quantifier_count', cleaned['tools.max_regex_quantifier_count'])
        set_tools_config_value('tools.max_regex_quantifier_expansion', cleaned['tools.max_regex_quantifier_expansion'])
    except Exception:
        # Cache refresh is best-effort; the DB write succeeded so the next
        # backend restart will pick the new values up.
        pass
    return await get_tools_config(request, user)


############################
# Token Caps
############################
#
# Per-target (user / group / model / api_key) token usage caps. Admin
# input is in "millions of tokens" (1 = 1M tokens) per the spec; the
# endpoint multiplies by 1_000_000 and the cap tracker stores raw
# tokens. 0 = no cap.
#
# The api_key's own cap is summed with the owning user cap (same
# pool): usage against an API key counts against BOTH targets. The
# pre-flight check iterates all applicable targets and returns the
# first-hit cap; the post-flight increment updates all targets. See
# utils/token_caps.py for the tracker.
############################


class TokenCapForm(BaseModel):
    target_type: str  # 'user' | 'group' | 'model' | 'api_key'
    target_id: str
    # Admin input is in millions of tokens (1 = 1M tokens). The endpoint
    # multiplies by 1_000_000 and the cap tracker stores raw tokens.
    hourly_millions: float = 0
    daily_millions: float = 0
    weekly_millions: float = 0
    monthly_millions: float = 0


class TokenCapsConfigForm(BaseModel):
    caps: list[TokenCapForm] = []


def _to_raw_tokens(cap: TokenCapForm) -> dict:
    """Convert the admin form's millions-of-tokens into raw tokens."""
    return {
        'target_type': cap.target_type,
        'target_id': cap.target_id,
        'hourly': int(cap.hourly_millions * 1_000_000),
        'daily': int(cap.daily_millions * 1_000_000),
        'weekly': int(cap.weekly_millions * 1_000_000),
        'monthly': int(cap.monthly_millions * 1_000_000),
    }


class BaseModelContextWindowsConfigForm(BaseModel):
    """The maximum context window of every base model."""

    default: int = 256000
    windows: dict[str, int] = {}


@router.get('/base-model-context-windows', response_model=BaseModelContextWindowsConfigForm)
async def get_base_model_context_windows(request: Request, user=Depends(get_admin_user)):
    """Return the per-base-model maximum context windows. Admin-only."""
    stored = await Config.get_many(
        'models.base_model_context_window_default',
        'models.base_model_context_windows',
    )
    default = stored.get('models.base_model_context_window_default') or 256000
    windows = stored.get('models.base_model_context_windows') or {}
    if not isinstance(windows, dict):
        windows = {}
    cleaned = {
        str(model_id): int(value)
        for model_id, value in windows.items()
        if isinstance(value, (int, float)) and int(value) > 0
    }
    return BaseModelContextWindowsConfigForm(default=int(default), windows=cleaned)


@router.post('/base-model-context-windows', response_model=BaseModelContextWindowsConfigForm)
async def set_base_model_context_windows(
    request: Request,
    form_data: BaseModelContextWindowsConfigForm,
    user=Depends(get_admin_user),
):
    """Replace the per-base-model maximum context windows.

    The default applies to every base model that has no explicit entry.
    A wrapper model is never listed here - it inherits its base model's
    window and may only lower it.
    """
    default = max(1, int(form_data.default or 256000))
    windows = {
        str(model_id): max(1, int(value))
        for model_id, value in (form_data.windows or {}).items()
        if str(model_id).strip() and isinstance(value, (int, float)) and int(value) > 0
    }
    await Config.upsert(
        {
            'models.base_model_context_window_default': default,
            'models.base_model_context_windows': windows,
        }
    )
    return await get_base_model_context_windows(request, user)


@router.get('/token-caps', response_model=TokenCapsConfigForm)
async def get_token_caps_config(request: Request, user=Depends(get_admin_user)):
    """Return the global per-target token-usage caps. Admin-only."""
    stored = (await Config.get('token_caps')) or []
    if not isinstance(stored, list):
        stored = []
    caps = [
        TokenCapForm(
            target_type=entry.get('target_type', 'user'),
            target_id=entry.get('target_id', ''),
            hourly_millions=(entry.get('hourly') or 0) / 1_000_000,
            daily_millions=(entry.get('daily') or 0) / 1_000_000,
            weekly_millions=(entry.get('weekly') or 0) / 1_000_000,
            monthly_millions=(entry.get('monthly') or 0) / 1_000_000,
        )
        for entry in stored
        if isinstance(entry, dict)
    ]
    return TokenCapsConfigForm(caps=caps)


@router.post('/token-caps', response_model=TokenCapsConfigForm)
async def set_token_caps_config(
    request: Request,
    form_data: TokenCapsConfigForm,
    user=Depends(get_admin_user),
):
    """Replace the per-target token-usage caps. Empty list = no caps.

    The frontend sends ``hourly_millions`` (and the three siblings) as
    floats; we convert to raw tokens at the boundary and persist the
    list. TokenCaps.check will sum across all applicable targets per
    request, so an api_key's own cap and the owning user's cap both
    apply to an api-key-authenticated call (per the spec: 'api_key cap
    summed with the owner's user cap').
    """
    cleaned = [_to_raw_tokens(cap) for cap in form_data.caps]
    await Config.upsert({'token_caps': cleaned})
    return await get_token_caps_config(request, user)


############################


class InterfaceVisibilityForm(BaseModel):
    visibility: dict[str, StrictBool]


@router.post('/interface/visibility', response_model=InterfaceVisibilityForm)
async def set_interface_visibility(request: Request, form_data: InterfaceVisibilityForm, user=Depends(get_admin_user)):
    await Config.upsert({'ui.visibility': form_data.visibility})
    await publish_event(
        request,
        EVENTS.CONFIG_UPDATED,
        actor=user,
        subject_id='interface',
        subject_type='config',
        data={'keys': ['ui.visibility']},
    )
    return form_data


# Connections Config


class ConnectionsConfigForm(BaseModel):
    ENABLE_BASE_MODELS_CACHE: bool


@router.get('/connections', response_model=ConnectionsConfigForm)
async def get_connections_config(request: Request, user=Depends(get_admin_user)):
    return await get_config_values(CONNECTIONS_CONFIG_KEYS)


@router.post('/connections', response_model=ConnectionsConfigForm)
async def set_connections_config(
    request: Request,
    form_data: ConnectionsConfigForm,
    user=Depends(get_admin_user),
):
    await Config.upsert(config_updates(form_data.model_dump(exclude_unset=True), CONNECTIONS_CONFIG_KEYS))
    values = await get_config_values(CONNECTIONS_CONFIG_KEYS)
    await publish_event(
        request,
        EVENTS.CONFIG_CONNECTIONS_UPDATED,
        actor=user,
        subject_id='connections',
        subject_type='config',
        data=values,
    )
    return values


class OAuthClientRegistrationForm(BaseModel):
    url: str
    client_id: str
    client_name: str | None = None
    client_secret: str | None = None
    oauth_server_url: str | None = None
    oauth_scope: str | None = None


@router.post('/oauth/clients/register')
async def register_oauth_client(
    request: Request,
    form_data: OAuthClientRegistrationForm,
    type: str | None = None,
    user=Depends(get_admin_user),
):
    if not ENABLE_TOOL_SERVERS:
        raise HTTPException(status_code=403, detail='Tool servers are disabled')

    try:
        oauth_client_id = form_data.client_id
        if type:
            oauth_client_id = f'{type}:{form_data.client_id}'

        oauth_server_url = form_data.oauth_server_url if form_data.oauth_server_url else form_data.url

        if form_data.client_secret:
            # Static credentials: skip dynamic registration, build from provided credentials
            oauth_client_info = await get_oauth_client_info_with_static_credentials(
                request,
                oauth_client_id,
                oauth_server_url,
                oauth_client_id=form_data.client_id,
                oauth_client_secret=form_data.client_secret,
                oauth_scope=form_data.oauth_scope,
            )
        else:
            oauth_client_info = await get_oauth_client_info_with_dynamic_client_registration(
                request, oauth_client_id, oauth_server_url, oauth_scope=form_data.oauth_scope
            )
        return {
            'status': True,
            'oauth_client_info': encrypt_data(oauth_client_info.model_dump(mode='json')),
        }
    except Exception as e:
        log.debug('Failed to register OAuth client: %s', e)
        raise HTTPException(
            status_code=400,
            detail=f'Failed to register OAuth client: {e}',
        )


# ToolServers Config


class ToolServerConnection(BaseModel):
    url: str
    path: str
    type: str | None = 'openapi'  # openapi, mcp
    auth_type: str | None
    forward_cookies: bool = False
    headers: dict | str | None = None
    key: str | None
    config: dict | None
    info: dict | None = None

    model_config = ConfigDict(extra='allow')


class ToolServersConfigForm(BaseModel):
    TOOL_SERVER_CONNECTIONS: list[ToolServerConnection]


@router.get('/tool_servers', response_model=ToolServersConfigForm)
async def get_tool_servers_config(request: Request, user=Depends(get_admin_user)):
    return {'TOOL_SERVER_CONNECTIONS': await Config.get('tool_server.connections')}


@router.post('/tool_servers', response_model=ToolServersConfigForm)
async def set_tool_servers_config(
    request: Request,
    form_data: ToolServersConfigForm,
    user=Depends(get_admin_user),
):
    existing_connections = await Config.get('tool_server.connections', []) or []
    for connection in existing_connections:
        server_type = connection.get('type', 'openapi')
        auth_type = connection.get('auth_type', 'none')

        if auth_type in ('oauth_2.1', 'oauth_2.1_static'):
            # Remove existing OAuth clients for tool servers
            server_id = (connection.get('info') or {}).get('id')
            client_key = f'{server_type}:{server_id}'

            try:
                request.app.state.oauth_client_manager.remove_client(client_key)
            except Exception:
                pass

    # Set new tool server connections
    connections = [connection.model_dump() for connection in form_data.TOOL_SERVER_CONNECTIONS]
    await Config.upsert({'tool_server.connections': connections})

    await set_tool_servers(request)

    for connection in connections if ENABLE_TOOL_SERVERS else []:
        server_type = connection.get('type', 'openapi')
        if server_type == 'mcp':
            server_id = (connection.get('info') or {}).get('id')
            auth_type = connection.get('auth_type', 'none')

            if auth_type in ('oauth_2.1', 'oauth_2.1_static') and server_id:
                try:
                    oauth_client_info = resolve_oauth_client_info(connection)
                    oauth_client_info = await recover_oauth_client_metadata(connection, oauth_client_info)
                    oauth_client_info = apply_connection_oauth_options(connection, oauth_client_info)
                    request.app.state.oauth_client_manager.add_client(
                        f'{server_type}:{server_id}',
                        OAuthClientInformationFull(**oauth_client_info),
                    )
                except Exception as e:
                    log.debug(
                        'Failed to add OAuth client for MCP tool server %s: %s',
                        server_id,
                        f'{type(e).__name__}: {e}' if str(e) else type(e).__name__,
                    )
                    continue

    await publish_event(
        request,
        EVENTS.CONFIG_TOOL_SERVERS_UPDATED,
        actor=user,
        subject_id='tool_server.connections',
        subject_type='config',
        data={'count': len(connections), 'types': [connection.get('type', 'openapi') for connection in connections]},
    )
    return {'TOOL_SERVER_CONNECTIONS': connections}


class MachineConnection(BaseModel):
    id: str | None = ''
    name: str | None = ''

    enabled: bool | None = True

    url: str
    path: str | None = '/openapi.json'

    key: str | None = ''
    auth_type: str | None = 'bearer'
    forward_cookies: bool = False

    config: dict | None = None

    server_type: str | None = None
    model_config = ConfigDict(extra='allow')


class MachinesConfigForm(BaseModel):
    # TERMINAL_SERVER_CONNECTIONS is the former name, still accepted.
    MACHINE_CONNECTIONS: list[MachineConnection] = Field(
        validation_alias=AliasChoices('MACHINE_CONNECTIONS', 'TERMINAL_SERVER_CONNECTIONS')
    )


@router.get('/machines')
async def get_machines_config(request: Request, user=Depends(get_admin_user)):
    return {'MACHINE_CONNECTIONS': await Config.get('machines.connections')}


@router.post('/machines')
async def set_machines_config(
    request: Request,
    form_data: MachinesConfigForm,
    user=Depends(get_admin_user),
):
    connections = [
        connection.model_dump(exclude={'policy', 'lifecycle'}) for connection in form_data.MACHINE_CONNECTIONS
    ]

    # Managed machines (SSH, this computer) are run by /api/v1/machines: the browser can rename
    # or disable them, but never change where they point or their key.
    stored = await Config.get('machines.connections', []) or []
    machines = {c['id']: c for c in stored if (c.get('ssh') or c.get('local')) and c.get('id')}
    for connection in connections:
        machine = machines.get(connection.get('id'))
        if machine:
            connection.pop('ssh', None)
            connection.pop('local', None)
            connection.update({k: machine[k] for k in ('url', 'key', 'ssh', 'local') if k in machine})
    # ssh:// and local:// entries that are not stored machines were removed elsewhere; never re-create them.
    connections = [
        c for c in connections if c.get('id') in machines or not str(c.get('url') or '').startswith(MANAGED_SCHEMES)
    ]
    # A page opened before a machine was added does not know about it, so keep machines the
    # form left out. Removing a machine goes through DELETE /api/v1/machines/{id}.
    submitted = {connection.get('id') for connection in connections}
    connections += [machine for machine_id, machine in machines.items() if machine_id not in submitted]

    await Config.upsert({'machines.connections': connections})

    await set_machines(request)

    await publish_event(
        request,
        EVENTS.CONFIG_MACHINES_UPDATED,
        actor=user,
        subject_id='machines.connections',
        subject_type='config',
        data={'count': len(connections)},
    )
    return {'MACHINE_CONNECTIONS': connections}


@router.post('/machines/verify')
async def verify_machine_connection(request: Request, form_data: MachineConnection, user=Depends(get_admin_user)):
    """
    Verify the connection to a terminal server by detecting its type.

    Tries GET {url}/api/v1/terminals/templates (orchestrator) then GET {url}/api/config
    (plain terminal).  Returns ``{status: true, type: "orchestrator"|"terminal"}``.
    """
    if not ENABLE_TOOL_SERVERS:
        raise HTTPException(status_code=403, detail='Tool servers are disabled')

    base_url = (form_data.url or '').rstrip('/')
    if not base_url:
        raise HTTPException(status_code=400, detail='Machine URL is required')

    headers = {}
    if form_data.auth_type in ('bearer', 'session') and form_data.key:
        headers.update(bearer_auth_header(form_data.key))

    timeout = aiohttp.ClientTimeout(total=AIOHTTP_CLIENT_TIMEOUT)
    if base_url.startswith(MANAGED_SCHEMES):
        from open_webui.utils.machines import get_machine_client

        client = get_machine_client(base_url, timeout=timeout)  # through the machine's socket
    else:
        client = aiohttp.ClientSession(trust_env=True, timeout=timeout)

    try:
        async with client as session:
            # Orchestrators expose a templates API; plain machines don't.
            try:
                async with session.get(
                    f'{base_url}/api/v1/terminals/templates', headers=headers, ssl=AIOHTTP_CLIENT_SESSION_SSL
                ) as resp:
                    if resp.ok:
                        return {'status': True, 'type': 'orchestrator'}
            except Exception:
                pass

            # Fall back to open-terminal config endpoint.
            try:
                async with session.get(
                    f'{base_url}/api/config', headers=headers, ssl=AIOHTTP_CLIENT_SESSION_SSL
                ) as resp:
                    if resp.ok:
                        return {'status': True, 'type': 'terminal'}
            except Exception:
                pass

    except Exception as e:
        log.debug('Failed to connect to the terminal server: %s', e)

    # Upstream v0.13.5 renamed the terminal-server concept to "machines" and
    # dropped the /terminal_servers/policy|lifecycle|refresh proxy routes
    # (the orchestrator policy/lifecycle/refresh calls now go through
    # routers/machines.py + routers/templates.py). The frontend that called
    # them was removed in the same upstream change, and set_terminal_servers
    # was renamed set_machines there, so these routes had no remaining
    # caller and no remaining helper.
    raise HTTPException(status_code=400, detail='Failed to connect to the machine')


@router.post('/tool_servers/verify')
async def verify_tool_servers_config(request: Request, form_data: ToolServerConnection, user=Depends(get_admin_user)):
    """
    Verify the connection to the tool server.
    """
    if not ENABLE_TOOL_SERVERS:
        raise HTTPException(status_code=403, detail='Tool servers are disabled')

    try:
        if form_data.type == 'mcp':
            if form_data.auth_type in ('oauth_2.1', 'oauth_2.1_static'):
                oauth_server_url = (
                    form_data.info.get('oauth_server_url')
                    if form_data.info and form_data.info.get('oauth_server_url')
                    else form_data.url
                )
                discovery_urls = await get_discovery_urls(oauth_server_url)
                for discovery_url in discovery_urls:
                    log.debug('Trying to fetch OAuth 2.1 discovery document from %s', discovery_url)
                    async with aiohttp.ClientSession(
                        trust_env=True,
                        timeout=aiohttp.ClientTimeout(total=AIOHTTP_CLIENT_TIMEOUT),
                        max_field_size=OAUTH_MAX_FIELD_SIZE,
                    ) as session:
                        async with session.get(
                            discovery_url, ssl=AIOHTTP_CLIENT_SESSION_SSL
                        ) as oauth_server_metadata_response:
                            if oauth_server_metadata_response.status == 200:
                                try:
                                    oauth_server_metadata = OAuthMetadata.model_validate(
                                        await oauth_server_metadata_response.json()
                                    )
                                    return {
                                        'status': True,
                                        'oauth_server_metadata': oauth_server_metadata.model_dump(mode='json'),
                                    }
                                except Exception as e:
                                    log.info('Failed to parse OAuth 2.1 discovery document: %s', e)
                                    raise HTTPException(
                                        status_code=400,
                                        detail=f'Failed to parse OAuth 2.1 discovery document from {discovery_url}',
                                    )

                raise HTTPException(
                    status_code=400,
                    detail=f'Failed to fetch OAuth 2.1 discovery document from {discovery_urls}',
                )
            else:
                try:
                    client = MCPClient()
                    headers = None

                    token = None
                    if form_data.auth_type == 'bearer':
                        token = form_data.key
                    elif form_data.auth_type == 'session':
                        token = request.state.token.credentials
                    elif form_data.auth_type == 'system_oauth':
                        oauth_token = None
                        try:
                            if request.cookies.get('oauth_session_id', None):
                                oauth_token = await request.app.state.oauth_manager.get_oauth_token(
                                    user.id,
                                    request.cookies.get('oauth_session_id', None),
                                )

                                if oauth_token:
                                    token = oauth_token.get('access_token', '')
                        except Exception as e:
                            pass
                    if token:
                        headers = {'Authorization': f'Bearer {token}'}

                    if form_data.headers and isinstance(form_data.headers, dict):
                        if headers is None:
                            headers = {}
                        custom_headers = await get_custom_headers(form_data.headers, user)
                        headers.update(custom_headers)

                    await client.connect(form_data.url, headers=headers)
                    specs = await client.list_tool_specs()
                    return {
                        'status': True,
                        'specs': specs,
                    }
                except Exception as e:
                    log.debug('Failed to create MCP client: %s', e)
                    raise HTTPException(
                        status_code=400,
                        detail=f'Failed to create MCP client',
                    )
                finally:
                    if client:
                        await client.disconnect()
        else:  # openapi
            token = None
            headers = None
            if form_data.auth_type == 'bearer':
                token = form_data.key
            elif form_data.auth_type == 'session':
                token = request.state.token.credentials
            elif form_data.auth_type == 'system_oauth':
                try:
                    if request.cookies.get('oauth_session_id', None):
                        oauth_token = await request.app.state.oauth_manager.get_oauth_token(
                            user.id,
                            request.cookies.get('oauth_session_id', None),
                        )

                        if oauth_token:
                            token = oauth_token.get('access_token', '')

                except Exception as e:
                    pass

            if token:
                headers = {'Authorization': f'Bearer {token}'}

            if form_data.headers and isinstance(form_data.headers, dict):
                if headers is None:
                    headers = {}
                custom_headers = await get_custom_headers(form_data.headers, user)
                headers.update(custom_headers)

            url = get_tool_server_url(form_data.url, form_data.path)
            return await get_tool_server_data(url, headers=headers)
    except HTTPException as e:
        raise e
    except Exception as e:
        log.debug('Failed to connect to the tool server: %s', e)
        raise HTTPException(
            status_code=400,
            detail=f'Failed to connect to the tool server',
        )


# Code Interpreter Config
class CodeInterpreterConfigForm(BaseModel):
    ENABLE_CODE_EXECUTION: bool
    CODE_EXECUTION_ENGINE: str
    CODE_EXECUTION_JUPYTER_URL: str | None
    CODE_EXECUTION_JUPYTER_AUTH: str | None
    CODE_EXECUTION_JUPYTER_AUTH_TOKEN: str | None
    CODE_EXECUTION_JUPYTER_AUTH_PASSWORD: str | None
    CODE_EXECUTION_JUPYTER_TIMEOUT: int | None
    ENABLE_CODE_INTERPRETER: bool
    CODE_INTERPRETER_ENGINE: str
    CODE_INTERPRETER_PROMPT_TEMPLATE: str | None
    CODE_INTERPRETER_JUPYTER_URL: str | None
    CODE_INTERPRETER_JUPYTER_AUTH: str | None
    CODE_INTERPRETER_JUPYTER_AUTH_TOKEN: str | None
    CODE_INTERPRETER_JUPYTER_AUTH_PASSWORD: str | None
    CODE_INTERPRETER_JUPYTER_TIMEOUT: int | None


@router.get('/code_execution', response_model=CodeInterpreterConfigForm)
async def get_code_execution_config(request: Request, user=Depends(get_admin_user)):
    return await get_config_values(CODE_EXECUTION_CONFIG_KEYS)


@router.post('/code_execution', response_model=CodeInterpreterConfigForm)
async def set_code_execution_config(
    request: Request, form_data: CodeInterpreterConfigForm, user=Depends(get_admin_user)
):
    await Config.upsert(config_updates(form_data.model_dump(), CODE_EXECUTION_CONFIG_KEYS))
    values = await get_config_values(CODE_EXECUTION_CONFIG_KEYS)
    await publish_event(
        request,
        EVENTS.CONFIG_CODE_EXECUTION_UPDATED,
        actor=user,
        subject_id='code_execution',
        subject_type='config',
        data={
            'code_execution_enabled': values.get('ENABLE_CODE_EXECUTION'),
            'code_execution_engine': values.get('CODE_EXECUTION_ENGINE'),
            'code_interpreter_enabled': values.get('ENABLE_CODE_INTERPRETER'),
            'code_interpreter_engine': values.get('CODE_INTERPRETER_ENGINE'),
        },
    )
    return values


# Set Default Models
class ModelsConfigForm(BaseModel):
    DEFAULT_MODELS: str | None
    DEFAULT_PINNED_MODELS: str | None
    MODEL_ORDER_LIST: list[str] | None
    DEFAULT_MODEL_METADATA: dict | None = None
    DEFAULT_MODEL_PARAMS: dict | None = None


@router.get('/models/defaults')
async def get_models_defaults(request: Request, user=Depends(get_verified_user)):
    return {
        'DEFAULT_MODEL_METADATA': await Config.get('models.default_metadata'),
        'DEFAULT_FUNCTION_CALLING': (await Config.get('models.default_params') or {}).get('function_calling'),
    }


@router.get('/models', response_model=ModelsConfigForm)
async def get_models_config(request: Request, user=Depends(get_admin_user)):
    return await get_config_values(MODELS_CONFIG_KEYS)


@router.post('/models', response_model=ModelsConfigForm)
async def set_models_config(request: Request, form_data: ModelsConfigForm, user=Depends(get_admin_user)):
    await Config.upsert(config_updates(form_data.model_dump(), MODELS_CONFIG_KEYS))
    values = await get_config_values(MODELS_CONFIG_KEYS)
    await publish_event(
        request,
        EVENTS.CONFIG_MODELS_UPDATED,
        actor=user,
        subject_id='models',
        subject_type='config',
        data={
            'default_models': values.get('DEFAULT_MODELS'),
            'default_pinned_models': values.get('DEFAULT_PINNED_MODELS'),
            'model_order_count': len(values.get('MODEL_ORDER_LIST') or []),
        },
    )
    return values


############################
# Per-base-model failover map
############################


class ModelFailoverEntry(BaseModel):
    model_id: str
    # NOTE: per-provider capability tags were removed (wrapper model's own
    # capabilities govern routing). `capabilities` keys on legacy stored
    # rows are ignored on validation and dropped on re-save.


class ModelFailoverMapForm(BaseModel):
    # Shape mirrors what's stored in PersistentConfig:
    # { "<base_model_id>": [ {model_id}, ... ] }
    MODEL_FAILOVER_MAP: dict[str, list[ModelFailoverEntry]]


@router.get('/models/failover', response_model=ModelFailoverMapForm)
async def get_model_failover_map(request: Request, user=Depends(get_admin_user)):
    """Return the global per-base-model failover map.

    Admin-only — the map describes infrastructure routing and shouldn't leak
    to regular users (matches how we hide `provider_selected` metadata from
    them on chat messages).
    """
    return {'MODEL_FAILOVER_MAP': (await Config.get('models.failover_map')) or {}}


@router.post('/models/failover', response_model=ModelFailoverMapForm)
async def set_model_failover_map(
    request: Request,
    form_data: ModelFailoverMapForm,
    user=Depends(get_admin_user),
):
    """Replace the failover map. Empty lists are dropped so the persisted
    value stays small and absence-of-key is the canonical 'no failover'."""
    cleaned = {
        base_id: [entry.model_dump() for entry in entries]
        for base_id, entries in form_data.MODEL_FAILOVER_MAP.items()
        if entries
    }
    await Config.upsert({'models.failover_map': cleaned})
    return {'MODEL_FAILOVER_MAP': cleaned}


############################
# Wrapper model provider chains
############################


class WrapperChainEntry(BaseModel):
    model_id: str
    # Max concurrent in-flight requests this provider accepts before the
    # failover resolver sinks it to the end of the candidate list.
    # None (or absent) = unlimited.
    max_concurrent: int | None = None


class WrapperProviderChainsForm(BaseModel):
    # A single global chain applied to every wrapper with
    # ``failover_source='global'``. Not keyed by wrapper id — set once,
    # applies everywhere.
    WRAPPER_PROVIDER_CHAINS: list[WrapperChainEntry]


@router.get('/models/wrapper-chains', response_model=WrapperProviderChainsForm)
async def get_wrapper_provider_chains(request: Request, user=Depends(get_admin_user)):
    """Return the global wrapper-model provider chain.

    Admin-only — describes infrastructure routing (same posture as the
    per-base-model failover map above).
    """
    stored = await Config.get('models.wrapper_provider_chains') or []
    # Backwards compat: an earlier fork version stored this as
    # ``{wrapper_id: [entries]}``. If we see a dict, treat it as the
    # legacy shape and surface an empty chain so the admin can re-save.
    if isinstance(stored, dict):
        log.warning(
            'models.wrapper_provider_chains stored in legacy per-wrapper dict format; '
            'clearing so the admin can re-save as a flat global chain.'
        )
        stored = []
    return {'WRAPPER_PROVIDER_CHAINS': stored}


@router.post('/models/wrapper-chains', response_model=WrapperProviderChainsForm)
async def set_wrapper_provider_chains(
    request: Request,
    form_data: WrapperProviderChainsForm,
    user=Depends(get_admin_user),
):
    """Replace the global wrapper provider chain. Entries with empty
    ``model_id`` are dropped so the persisted value stays small.
    """
    cleaned = [entry.model_dump() for entry in form_data.WRAPPER_PROVIDER_CHAINS if entry.model_id]
    await Config.upsert({'models.wrapper_provider_chains': cleaned})
    return {'WRAPPER_PROVIDER_CHAINS': cleaned}


############################
# Failover capacity queue
############################

FAILOVER_QUEUE_CONFIG_KEYS = {
    'max_queue_length': 'chat.failover_queue.max_queue_length',
    'poll_interval_seconds': 'chat.failover_queue.poll_interval_seconds',
    'full_message': 'chat.failover_queue.full_message',
}


class FailoverQueueConfigForm(BaseModel):
    # Max simultaneous waiting requests — GLOBAL across all uvicorn workers
    # (coordinated in Redis when REDIS_URL is set; per-worker only when
    # Redis is unavailable) — when every failover provider is at its
    # max_concurrent limit. 0 = queue disabled — all-at-capacity requests
    # get an immediate 429 with full_message.
    max_queue_length: int = 10
    # Seconds between in-flight re-checks while queued (clamped to 0.5 on
    # save to prevent a hot-spin).
    poll_interval_seconds: float = 2.0
    # Detail text returned with the 429 when the queue is full / the wait
    # deadline elapses / the client disconnects while queued.
    full_message: str = DEFAULT_QUEUE_FULL_MESSAGE


@router.get('/failover-queue', response_model=FailoverQueueConfigForm)
async def get_failover_queue_config(user=Depends(get_admin_user)):
    """Return the failover capacity queue config (admin-only — same posture
    as the other failover routing settings). Falls back to the DEFAULT_CONFIG
    values when nothing has been persisted yet."""
    values = await get_config_values(FAILOVER_QUEUE_CONFIG_KEYS)
    return FailoverQueueConfigForm(
        max_queue_length=values.get('max_queue_length', 10),
        poll_interval_seconds=values.get('poll_interval_seconds', 2.0),
        full_message=values.get('full_message') or DEFAULT_QUEUE_FULL_MESSAGE,
    )


@router.post('/failover-queue', response_model=FailoverQueueConfigForm)
async def set_failover_queue_config(
    request: Request,
    form_data: FailoverQueueConfigForm,
    user=Depends(get_admin_user),
):
    """Replace the failover capacity queue config.

    Validation:
    - ``max_queue_length`` must be >= 0. 0 is allowed and means "reject
      all": the queue is effectively disabled and all-at-capacity requests
      return 429 immediately.
    - ``poll_interval_seconds`` is clamped UP to 0.5s to prevent a
      hot-spin against the in-flight counters.
    - ``full_message`` must be a non-empty string (it is the only user-
      facing text in the 429).
    """
    if form_data.max_queue_length < 0:
        raise HTTPException(
            status_code=400,
            detail='max_queue_length must be >= 0 (0 disables the queue: all-at-capacity requests are rejected immediately)',
        )
    if not (form_data.full_message or '').strip():
        raise HTTPException(status_code=400, detail='full_message must be a non-empty string')

    # Keep the clamp in lockstep with the runtime guard in
    # utils/failover.py (MIN_POLL_INTERVAL_SECONDS).
    clamped_interval = max(form_data.poll_interval_seconds, MIN_POLL_INTERVAL_SECONDS)

    await Config.upsert(
        {
            'chat.failover_queue.max_queue_length': form_data.max_queue_length,
            'chat.failover_queue.poll_interval_seconds': clamped_interval,
            'chat.failover_queue.full_message': form_data.full_message,
        }
    )
    return FailoverQueueConfigForm(
        max_queue_length=form_data.max_queue_length,
        poll_interval_seconds=clamped_interval,
        full_message=form_data.full_message,
    )


class RagVisionConfigForm(BaseModel):
    # Optional model id used to describe images for Vision Image RAG when the
    # chatting model is not vision-capable. Empty string = disabled.
    VISION_SUPPORT_MODEL: str = ''
    # Admin-configurable system prompt for the vision support model. When set,
    # completely replaces the chatting model's system prompt for the describe call.
    VISION_SYSTEM_PROMPT: str = ''


@router.get('/rag/vision', response_model=RagVisionConfigForm)
async def get_rag_vision_config(request: Request, user=Depends(get_admin_user)):
    """Return the global vision-support model and system prompt used by Vision Image RAG."""
    return {
        'VISION_SUPPORT_MODEL': (await Config.get('rag.vision.support_model')) or '',
        'VISION_SYSTEM_PROMPT': (await Config.get('rag.vision.system_prompt')) or '',
    }


@router.post('/rag/vision', response_model=RagVisionConfigForm)
async def set_rag_vision_config(
    request: Request,
    form_data: RagVisionConfigForm,
    user=Depends(get_admin_user),
):
    """Set the global vision-support model and system prompt. Empty string for
    the model disables the non-vision fallback. Empty system prompt restores
    the default behavior (chatting model's system prompt is used)."""
    support_model = (form_data.VISION_SUPPORT_MODEL or '').strip()
    system_prompt = (form_data.VISION_SYSTEM_PROMPT or '').strip()
    await Config.upsert(
        {
            'rag.vision.support_model': support_model,
            'rag.vision.system_prompt': system_prompt,
        }
    )
    return {
        'VISION_SUPPORT_MODEL': support_model,
        'VISION_SYSTEM_PROMPT': system_prompt,
    }


class SubagentsConfigForm(BaseModel):
    ENABLE_SUBAGENTS: bool
    SUBAGENTS_MAX_CONCURRENT: int | None = Field(default=None, gt=0)
    SUBAGENTS_MAX_ASYNC: int | None = Field(default=None, gt=0)
    SUBAGENTS_MAX_ITERATIONS: int | None = Field(default=None, gt=0)
    SUBAGENTS_MAX_OUTPUT: int | None = Field(default=None, gt=0)
    SUBAGENTS_SYSTEM_PROMPT: str

    @field_validator(
        'SUBAGENTS_MAX_CONCURRENT',
        'SUBAGENTS_MAX_ASYNC',
        'SUBAGENTS_MAX_ITERATIONS',
        'SUBAGENTS_MAX_OUTPUT',
        mode='before',
    )
    @classmethod
    def normalize_limit(cls, value):
        return None if value in ('', 0) else value

    @field_validator('SUBAGENTS_MAX_CONCURRENT', 'SUBAGENTS_MAX_ASYNC', mode='before')
    @classmethod
    def normalize_legacy_unlimited(cls, value):
        return None if value == -1 else value


@router.get('/subagents', response_model=SubagentsConfigForm)
async def get_subagents_config(user=Depends(get_admin_user)):
    return await get_config_values(SUBAGENTS_CONFIG_KEYS)


@router.post('/subagents', response_model=SubagentsConfigForm)
async def set_subagents_config(
    request: Request,
    form_data: SubagentsConfigForm,
    user=Depends(get_admin_user),
):
    await Config.upsert(config_updates(form_data.model_dump(), SUBAGENTS_CONFIG_KEYS))
    values = await get_config_values(SUBAGENTS_CONFIG_KEYS)
    await publish_event(
        request,
        EVENTS.CONFIG_UPDATED,
        actor=user,
        subject_id='subagents',
        subject_type='config',
        data={'enabled': values.get('ENABLE_SUBAGENTS')},
    )
    return values


class RouterModelRoute(BaseModel):
    model_id: str
    condition: str | None = None
    pattern: str | None = None
    model_config = ConfigDict(extra='forbid')

    @field_validator('condition', 'pattern', mode='before')
    @classmethod
    def normalize_empty(cls, value):
        return value if (value or '').strip() else None

    @model_validator(mode='after')
    def validate_match(self):
        if self.condition and self.pattern:
            raise ValueError('A route can have a condition or a pattern, not both.')
        if self.pattern:
            try:
                re.compile(self.pattern)
            except re.error as e:
                raise ValueError(f'Invalid pattern: {e}')
        return self


class RouterModelMeta(BaseModel):
    routes: list[RouterModelRoute] = Field(min_length=1)
    strategy: Literal['first', 'random'] = 'first'
    model_config = ConfigDict(extra='allow')

    @model_validator(mode='before')
    @classmethod
    def drop_access_grants(cls, data):
        # Access lives on the model row (/models/model/access/update), like any model.
        if isinstance(data, dict):
            data = {key: value for key, value in data.items() if key != 'access_grants'}
        return data

    @field_validator('routes')
    @classmethod
    def group_routes(cls, routes):
        # Stored in the order they're evaluated: patterns, conditions, defaults.
        return (
            [route for route in routes if route.pattern]
            + [route for route in routes if route.condition]
            + [route for route in routes if not (route.pattern or route.condition)]
        )


class RouterModelDecisionsConfig(BaseModel):
    api_base_url: str = 'https://api.openai.com/v1'
    api_key: str = ''
    model: str = 'gpt-6-luna'
    threshold: float = Field(default=0.5, ge=0, le=1)
    prompt: str = ''


class RouterModelConfig(BaseModel):
    decisions: RouterModelDecisionsConfig | None = None
    model_config = ConfigDict(extra='allow')


class RouterModel(BaseModel):
    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    meta: RouterModelMeta
    config: RouterModelConfig = Field(default_factory=RouterModelConfig)

    @model_validator(mode='after')
    def validate_decisions(self):
        if any(route.condition for route in self.meta.routes):
            decisions = self.config.decisions
            if not decisions:
                raise ValueError('Routes with a condition need a Decisions API.')
            try:
                validate_decisions_config(decisions.api_base_url.strip(), decisions.model.strip())
            except ToolSearchError as e:
                raise ValueError(str(e))
        else:
            self.config.decisions = None
        return self


class RouterModelsConfigForm(BaseModel):
    ROUTER_MODELS: list[RouterModel]

    @field_validator('ROUTER_MODELS')
    @classmethod
    def validate_unique_ids(cls, value):
        ids = [model.id for model in value]
        if len(ids) != len(set(ids)):
            raise ValueError('Router model IDs must be unique.')
        return value


@router.get('/router_models', response_model=RouterModelsConfigForm)
async def get_router_models_config(user=Depends(get_admin_user)):
    return await get_config_values(ROUTER_MODELS_CONFIG_KEYS)


@router.post('/router_models', response_model=RouterModelsConfigForm)
async def set_router_models_config(
    request: Request,
    form_data: RouterModelsConfigForm,
    user=Depends(get_admin_user),
):
    from open_webui.utils.models import get_all_models

    if not request.app.state.MODELS:
        await get_all_models(request, user=user)
    models = request.app.state.MODELS
    router_model_ids = {model.id for model in form_data.ROUTER_MODELS}

    for router_model in form_data.ROUTER_MODELS:
        existing = models.get(router_model.id)
        if existing and existing.get('owned_by') != 'router':
            raise HTTPException(400, f'Model ID "{router_model.id}" is already in use.')
        for route in router_model.meta.routes:
            if route.model_id in router_model_ids or (models.get(route.model_id) or {}).get('owned_by') == 'router':
                raise HTTPException(400, 'A route cannot use another router model.')

    previous_ids = {model.get('id') for model in await Config.get('router.models', []) or []}
    await Config.upsert(
        config_updates(
            form_data.model_dump(exclude_none=True),
            ROUTER_MODELS_CONFIG_KEYS,
        )
    )
    # A deleted router model takes its model row (and access grants) with it.
    for model_id in previous_ids - router_model_ids:
        if await Models.get_model_by_id(model_id):
            await Models.delete_model_by_id(model_id)
    values = await get_config_values(ROUTER_MODELS_CONFIG_KEYS)
    await publish_event(
        request,
        EVENTS.CONFIG_UPDATED,
        actor=user,
        subject_id='router_models',
        subject_type='config',
        data={'count': len(values.get('ROUTER_MODELS') or [])},
    )
    return values


class PromptSuggestion(BaseModel):
    title: list[str]
    content: str


class SetDefaultSuggestionsForm(BaseModel):
    suggestions: list[PromptSuggestion] | None
    i18n: dict[str, Any] | None = None


@router.post('/suggestions', response_model=dict)
async def set_default_suggestions(
    request: Request,
    form_data: SetDefaultSuggestionsForm,
    user=Depends(get_admin_user),
):
    data = form_data.model_dump()
    await Config.upsert(
        {
            'ui.prompt_suggestions': data['suggestions'],
            'ui.prompt_suggestions_i18n': data.get('i18n') or {},
        }
    )
    suggestions = await Config.get('ui.prompt_suggestions')
    suggestions_i18n = await Config.get('ui.prompt_suggestions_i18n')
    await publish_event(
        request,
        EVENTS.CONFIG_SUGGESTIONS_UPDATED,
        actor=user,
        subject_id='ui.prompt_suggestions',
        subject_type='config',
        data={'count': len(suggestions or [])},
    )
    return {'suggestions': suggestions, 'i18n': suggestions_i18n}


# Set Banners


class SetBannersForm(BaseModel):
    banners: list[BannerModel]


@router.post('/banners', response_model=list[BannerModel])
async def set_banners(
    request: Request,
    form_data: SetBannersForm,
    user=Depends(get_admin_user),
):
    data = form_data.model_dump()
    await Config.upsert({'ui.banners': data['banners']})
    banners = await Config.get('ui.banners')
    await publish_event(
        request,
        EVENTS.CONFIG_BANNERS_UPDATED,
        actor=user,
        subject_id='ui.banners',
        subject_type='config',
        data={'count': len(banners or [])},
    )
    return banners


@router.get('/banners', response_model=list[BannerModel])
async def get_banners(
    request: Request,
    user=Depends(get_verified_user),
):
    return await Config.get('ui.banners')


class ApiToolsConfigForm(BaseModel):
    enabled: bool = False
    allowed_categories: list[str] = ['time', 'knowledge', 'web_search']
    allow_tool_servers: bool = False
    # Models excluded from API Tools (admin-panel per-model opt-out).
    # Works for base/connection models too — no workspace DB row needed.
    opt_out_models: list[str] = []


@router.get('/api-tools', response_model=ApiToolsConfigForm)
async def get_api_tools_config(request: Request, user=Depends(get_admin_user)):
    return {
        'enabled': bool(await Config.get('chat.api_tools.enabled', False)),
        'allowed_categories': (await Config.get('chat.api_tools.allowed_categories'))
        or ['time', 'knowledge', 'web_search'],
        'allow_tool_servers': bool(await Config.get('chat.api_tools.allow_tool_servers', False)),
        'opt_out_models': (await Config.get('chat.api_tools.opt_out_models')) or [],
    }


@router.post('/api-tools', response_model=ApiToolsConfigForm)
async def set_api_tools_config(request: Request, form_data: ApiToolsConfigForm, user=Depends(get_admin_user)):
    await Config.upsert(
        {
            'chat.api_tools.enabled': form_data.enabled,
            'chat.api_tools.allowed_categories': form_data.allowed_categories,
            'chat.api_tools.allow_tool_servers': form_data.allow_tool_servers,
            'chat.api_tools.opt_out_models': form_data.opt_out_models,
        }
    )
    return {
        'enabled': form_data.enabled,
        'allowed_categories': form_data.allowed_categories,
        'allow_tool_servers': form_data.allow_tool_servers,
        'opt_out_models': form_data.opt_out_models,
    }
