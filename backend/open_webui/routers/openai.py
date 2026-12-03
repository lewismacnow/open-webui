from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from typing import Any, Optional, Union

from urllib.parse import quote, urlparse

import aiofiles
import aiohttp
from aiocache import cached
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    PlainTextResponse,
    StreamingResponse,
)
from open_webui.config import (
    CACHE_DIR,
)
from open_webui.constants import ERROR_MESSAGES
from open_webui.env import (
    AIOHTTP_CLIENT_SESSION_SSL,
    AIOHTTP_CLIENT_TIMEOUT_MODEL_LIST,
    BYPASS_MODEL_ACCESS_CONTROL,
    ENABLE_FORWARD_USER_INFO_HEADERS,
    ENABLE_OPENAI_API_PASSTHROUGH,
    MODELS_CACHE_TTL,
    REDIS_KEY_PREFIX,
)
from open_webui.events import EVENTS, publish_event, publish_model_provider_request_failed
from open_webui.internal.db import get_async_session
from open_webui.models.access_grants import AccessGrants
from open_webui.models.config import Config
from open_webui.models.groups import Groups
from open_webui.models.models import Models
from open_webui.utils.tether import RelayClient, get_tether_connections
from open_webui.models.users import UserModel
from open_webui.utils.access_control import check_model_access, has_connection_access, has_permission
from open_webui.utils.anthropic import ANTHROPIC_VERSION, get_anthropic_models, is_anthropic_url
from open_webui.utils.audit import set_audit_model
from open_webui.utils.auth import get_admin_user, get_verified_user
from open_webui.utils.aws import sign_aws_request
from open_webui.utils.headers import bearer_auth_header, get_headers_and_cookies, include_user_info_headers
from open_webui.utils.json_codec import JSONCodec
from open_webui.utils.misc import convert_logit_bias_input_to_json, get_provider_function, stream_chunks_handler

from open_webui.utils.misc import convert_logit_bias_input_to_json, get_provider_function, merge_tool_call_batches

from open_webui.utils.model_ids import strip_provider_model_prefix
from open_webui.utils import provider_inflight
from open_webui.utils.payload import (
    apply_model_params_to_body_openai,
    apply_system_prompt_to_body,
)
from open_webui.utils.response import convert_responses_usage_to_chat_completions, get_responses_finish_reason
from open_webui.utils.session_pool import (
    cleanup_response,
    get_client_timeout,
    get_session,
    prefetch_stream_bytes,
    prefetched_stream_wrapper,
    stream_wrapper,
)
from open_webui.utils.failover import (
    ProviderCandidate,
    RetryableProviderError,
    acquire_capacity_or_queue,
    is_retryable_error,
    parse_retry_after,
    resolve_failover_candidates,
)
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

log = logging.getLogger(__name__)


# Utility functions
# Let the responses returned through this gate be worth
# the question that summoned them.

# Headers that become stale after aiohttp auto-decompresses the upstream
# response body.  Forwarding them verbatim causes desktop / programmatic
# clients to attempt decompression of an already-decoded payload, resulting
# in ZlibError.  See https://github.com/aio-libs/aiohttp/issues/4462.
# Also drop server and date: uvicorn adds its own and forwarding both duplicates them.
_STRIP_PROXY_HEADERS = frozenset({'content-encoding', 'content-length', 'transfer-encoding', 'server', 'date'})
_MODEL_LIST_TIMEOUT = aiohttp.ClientTimeout(total=AIOHTTP_CLIENT_TIMEOUT_MODEL_LIST)
_UNSUPPORTED_OPENAI_MODEL_KEYWORDS = ('babbage', 'dall-e', 'davinci', 'embedding', 'tts', 'whisper')
BASE_MODELS_CACHE_KEY = f'{REDIS_KEY_PREFIX}:models:base'


def _clean_proxy_headers(raw_headers) -> dict:
    """Return a copy of *raw_headers* without the encoding, server and date headers."""
    return {k: v for k, v in raw_headers.items() if k.lower() not in _STRIP_PROXY_HEADERS}


async def send_get_request(
    request: Request = None,
    url=None,
    key=None,
    user: UserModel = None,
    config=None,
):
    try:
        async with aiohttp.ClientSession(
            timeout=_MODEL_LIST_TIMEOUT, trust_env=True, middlewares=(sign_aws_request,)
        ) as session:
            if request and config:
                headers, cookies = await get_headers_and_cookies(request, url, key, config, user=user)
            else:
                headers = {
                    **({'Authorization': f'Bearer {key}'} if key else {}),
                }
                cookies = None

                if ENABLE_FORWARD_USER_INFO_HEADERS and user:
                    headers = include_user_info_headers(headers, user, request=request)

            async with session.get(
                url,
                headers=headers,
                cookies=cookies,
                ssl=AIOHTTP_CLIENT_SESSION_SSL,
            ) as response:
                return await response.json(loads=JSONCodec.loads)
    except Exception as e:
        # Handle connection error here
        log.error(f'Connection error: {e}')
        return None


async def get_models_request(
    request: Request = None,
    url=None,
    key=None,
    user: UserModel = None,
    config=None,
):
    if is_anthropic_url(url):
        return await get_anthropic_models(url, key, user=user)
    return await send_get_request(request, f'{url}/models', key, user=user, config=config)


def openai_reasoning_model_handler(payload):
    """
    Handle reasoning model specific parameters
    """
    if 'max_tokens' in payload:
        # Convert "max_tokens" to "max_completion_tokens" for all reasoning models
        payload['max_completion_tokens'] = payload['max_tokens']
        del payload['max_tokens']

    # Handle system role conversion based on model type
    if payload['messages'][0]['role'] == 'system':
        model_lower = payload['model'].lower()
        # Legacy models use "user" role instead of "system"
        if model_lower.startswith('o1-mini') or model_lower.startswith('o1-preview'):
            payload['messages'][0]['role'] = 'user'
        else:
            payload['messages'][0]['role'] = 'developer'

    return payload


# API routes

router = APIRouter()

LLAMACPP_LOADED_STATES = {'loaded', 'sleeping'}
LLAMACPP_UNLOADED_STATES = {'loading', 'unloaded'}
MODEL_MANAGEMENT_ENDPOINTS = {
    'llama.cpp': {
        'list': '/models',
        'download': '/models',
        'delete': '/models',
        'load': '/models/load',
        'unload': '/models/unload',
        'sse': '/models/sse',
    },
    'lmstudio': {
        'list': '/api/v1/models',
        'download': '/api/v1/models/download',
        'download_status': '/api/v1/models/download/status/{job_id}',
        'load': '/api/v1/models/load',
        'unload': '/api/v1/models/unload',
    },
}


def get_model_management_root_url(url: str, provider: str) -> str:
    root_url = url.rstrip('/')
    if provider in ('llama.cpp', 'lmstudio'):
        for suffix in ('/api/v1', '/api/v0', '/v1'):
            if root_url.endswith(suffix):
                return root_url.removesuffix(suffix)

    return root_url


def get_provider_model_loaded_state(model: dict, provider: str, manual_model_ids: bool = False) -> bool | None:
    if provider == 'lmstudio':
        if model.get('loaded_instances'):
            return True

        state = model.get('state')
        if state == 'loaded':
            return True
        if state == 'not-loaded':
            return False

        return None

    if provider != 'llama.cpp':
        return None

    status = model.get('status')
    if isinstance(status, dict):
        value = status.get('value')
        if value in LLAMACPP_LOADED_STATES:
            return True
        if value in LLAMACPP_UNLOADED_STATES:
            return False

    if not manual_model_ids and 'status' not in model:
        return True

    return None


OPENAI_CONFIG_KEYS = {
    'ENABLE_OPENAI_API': 'openai.enable',
    'OPENAI_API_BASE_URLS': 'openai.api_base_urls',
    'OPENAI_API_KEYS': 'openai.api_keys',
    'OPENAI_API_CONFIGS': 'openai.api_configs',
}


async def get_openai_config() -> dict:
    values = await Config.get_many(*OPENAI_CONFIG_KEYS.values())
    return {field: values[storage_key] for field, storage_key in OPENAI_CONFIG_KEYS.items() if storage_key in values}


async def get_openai_runtime_config() -> tuple[bool, list[str], list[str], dict]:
    values = await Config.get_many('openai.enable', 'openai.api_base_urls', 'openai.api_keys', 'openai.api_configs')
    return (
        values.get('openai.enable'),
        values.get('openai.api_base_urls') or [],
        values.get('openai.api_keys') or [],
        values.get('openai.api_configs') or {},
    )


async def normalize_openai_api_keys(api_base_urls: list[str], api_keys: list[str]) -> list[str]:
    if len(api_keys) > len(api_base_urls):
        api_keys = api_keys[: len(api_base_urls)]
    elif len(api_keys) < len(api_base_urls):
        api_keys = [*api_keys, *([''] * (len(api_base_urls) - len(api_keys)))]

    await Config.upsert({'openai.api_keys': api_keys})
    return api_keys


async def get_openai_connection(idx: int) -> tuple[str, str, dict]:
    _, api_base_urls, api_keys, api_configs = await get_openai_runtime_config()
    url = api_base_urls[idx]
    key = api_keys[idx]
    api_config = api_configs.get(str(idx), api_configs.get(url, {}))
    return url, key, api_config


@cached(ttl=MODELS_CACHE_TTL, key_builder=lambda _func, user: f'openai_tether_models_{user.id}')
async def get_tether_models(user) -> dict[str, dict]:
    """Models of the OpenAI-compatible connections the user added in Tether, listed through it."""

    async def fetch(presence, item) -> list[dict]:
        base_url = f'tether://{presence["connection_id"]}'
        async with RelayClient(user.id, item['service'], timeout=10) as client:
            async with client.get(f'{base_url}/models') as response:
                if response.status >= 400:
                    raise RuntimeError(f'HTTP {response.status}')
                ids = [model['id'] for model in (await response.json()).get('data', []) if model.get('id')]
        return [
            {
                'id': model_id,
                'name': model_id,
                'object': 'model',
                'created': int(time.time()),
                'owned_by': 'openai',
                'connection_type': 'local',
                'tags': [{'name': f'{presence["name"]} · {item["name"]}'}],
                'owner_id': user.id,
                'base_url': base_url,
                'service': item['service'],
            }
            for model_id in ids
        ]

    sources = await get_tether_connections(user.id, 'openai')
    results = await asyncio.gather(*(fetch(*source) for source in sources), return_exceptions=True)
    models = {}
    for (presence, item), result in zip(sources, results):
        if isinstance(result, BaseException):
            log.info('Could not list models from %s on %s: %s', item['name'], presence['name'], result)
            continue
        for model in result:
            models.setdefault(model['id'], model)
    return models


async def get_tether_model(request: Request, user, model_id) -> dict | None:
    """The user's own model with this id, unless a shared model already has it."""
    if not user or not isinstance(model_id, str) or request.app.state.MODELS.get(model_id) is not None:
        return None
    return (await get_tether_models(user)).get(model_id)


async def clear_models_cache(request: Request):
    await get_all_models.cache.clear()
    await get_tether_models.cache.clear()
    redis = getattr(request.app.state, 'redis', None)
    if redis is not None:
        await redis.delete(BASE_MODELS_CACHE_KEY)
    request.app.state.BASE_MODELS = []
    request.app.state.OPENAI_MODELS = {}
    request.app.state.OPENAI_MODELS_BASE_URLS = []
    models = getattr(request.app.state, 'MODELS', None)
    if hasattr(models, 'clear'):
        models.clear()
    else:
        request.app.state.MODELS = {}


async def get_model_management_connection(url_idx: int) -> tuple[str, str, dict, str]:
    if not await Config.get('openai.enable'):
        raise HTTPException(status_code=503, detail='OpenAI API is disabled')

    try:
        url, key, api_config = await get_openai_connection(url_idx)
    except IndexError:
        raise HTTPException(status_code=404, detail='Connection not found')

    provider = api_config.get('provider', '')
    if provider not in MODEL_MANAGEMENT_ENDPOINTS:
        raise HTTPException(
            status_code=400,
            detail=f'Provider "{provider or "default"}" does not support model management',
        )

    return get_model_management_root_url(url, provider), key, api_config, provider


def get_model_management_path(provider: str, operation: str, path_params: dict | None = None) -> str:
    try:
        path = MODEL_MANAGEMENT_ENDPOINTS[provider][operation]
    except KeyError:
        raise HTTPException(status_code=400, detail=f'Provider "{provider}" does not support {operation}')

    return path.format(**(path_params or {}))


def get_model_management_payload(provider: str, operation: str, payload: dict | None) -> dict | None:
    if provider == 'lmstudio' and operation == 'unload' and payload:
        return {'instance_id': payload.get('instance_id') or payload.get('model')}

    return payload


async def send_model_management_request(
    request: Request,
    url_idx: int,
    operation: str,
    method: str = 'GET',
    payload: dict | None = None,
    query: dict | None = None,
    path_params: dict | None = None,
    stream: bool = False,
    user: UserModel | None = None,
):
    root_url, key, api_config, provider = await get_model_management_connection(url_idx)
    path = get_model_management_path(provider, operation, path_params=path_params)
    payload = get_model_management_payload(provider, operation, payload)
    headers, cookies = await get_headers_and_cookies(request, root_url, key, api_config, user=user)

    response = None
    streaming = False
    try:
        session = await get_session()
        response = await session.request(
            method,
            f'{root_url}{path}',
            json=payload,
            params=query,
            headers=headers,
            cookies=cookies,
            ssl=AIOHTTP_CLIENT_SESSION_SSL,
            timeout=get_client_timeout(stream=stream),
        )

        if not response.ok:
            try:
                error = await response.json(loads=JSONCodec.loads)
            except Exception:
                error = await response.text()
            raise HTTPException(status_code=response.status, detail=error)

        if stream:
            streaming = True
            return StreamingResponse(
                stream_wrapper(response, passthrough=True),
                status_code=response.status,
                headers=_clean_proxy_headers(response.headers),
            )

        try:
            return await response.json(loads=JSONCodec.loads)
        except Exception:
            return {'success': True}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=response.status if response else 500, detail=str(e))
    finally:
        if not streaming:
            await cleanup_response(response)


async def get_anthropic_request_target(request: Request, form_data: dict, user: UserModel):
    """Resolve the upstream connection, payload and auth headers for a native Anthropic request."""
    requested_model = form_data.get('model')
    if not requested_model:
        raise HTTPException(status_code=400, detail='model is required')

    payload = {**form_data}
    model_id = requested_model
    model_info = await Models.get_model_by_id(model_id)
    await check_model_access(user, model_info, BYPASS_MODEL_ACCESS_CONTROL)

    if model_info and model_info.base_model_id:
        model_id = model_info.base_model_id
        payload['model'] = model_id

    models = request.app.state.OPENAI_MODELS
    if not models or model_id not in models:
        await get_all_models(request, user=user)
        models = request.app.state.OPENAI_MODELS

    model = models.get(model_id)
    if not model or 'urlIdx' not in model:
        raise HTTPException(status_code=404, detail=ERROR_MESSAGES.MODEL_NOT_FOUND())

    url, key, api_config = await get_openai_connection(model['urlIdx'])
    prefix_id = api_config.get('prefix_id')
    payload['model'] = strip_provider_model_prefix(payload['model'], prefix_id)

    headers, cookies = await get_headers_and_cookies(request, url, key, api_config, user=user)

    # Anthropic's native endpoints reject bearer auth, the key belongs in x-api-key.
    if is_anthropic_url(url):
        headers.setdefault('anthropic-version', ANTHROPIC_VERSION)
        if api_config.get('auth_type') in (None, 'bearer'):
            headers.pop('Authorization', None)
            headers.setdefault('x-api-key', key)

    return requested_model, payload, url, key, headers, cookies


async def count_anthropic_tokens(request: Request, form_data: dict, user: UserModel) -> int:
    """Forward an Anthropic token-count request through an OpenAI-compatible connection."""
    requested_model, payload, url, key, headers, cookies = await get_anthropic_request_target(request, form_data, user)
    request_url = f'{url.rstrip("/")}/messages/count_tokens'
    response = None

    try:
        session = await get_session()
        response = await session.request(
            method='POST',
            url=request_url,
            data=JSONCodec.dumps(payload),
            headers=headers,
            cookies=cookies,
            ssl=AIOHTTP_CLIENT_SESSION_SSL,
            timeout=get_client_timeout(),
        )

        try:
            response_data = await response.json(loads=JSONCodec.loads)
        except Exception:
            response_data = await response.text()

        if response.status >= 400:
            await publish_model_provider_request_failed(
                request,
                actor=user,
                provider='openai-compatible',
                base_url=url,
                api_key=key,
                status=response.status,
                requested_model=requested_model,
                upstream_error=response_data,
            )
            raise HTTPException(status_code=response.status, detail=response_data)

        input_tokens = response_data.get('input_tokens') if isinstance(response_data, dict) else None
        if isinstance(input_tokens, bool) or not isinstance(input_tokens, int) or input_tokens < 0:
            raise HTTPException(status_code=502, detail='Invalid token-count response from upstream provider')

        return input_tokens
    except HTTPException:
        raise
    except Exception:
        log.exception('Failed to count Anthropic tokens for model %s', requested_model)
        raise HTTPException(status_code=502, detail=ERROR_MESSAGES.SERVER_CONNECTION_ERROR)
    finally:
        await cleanup_response(response)


@router.get('/config')
async def get_config(request: Request, user=Depends(get_admin_user)):
    return await get_openai_config()


class OpenAIConfigForm(BaseModel):
    ENABLE_OPENAI_API: bool | None = None
    OPENAI_API_BASE_URLS: list[str]
    OPENAI_API_KEYS: list[str]
    OPENAI_API_CONFIGS: dict


@router.post('/config/update')
async def update_config(request: Request, form_data: OpenAIConfigForm, user=Depends(get_admin_user)):
    api_keys = form_data.OPENAI_API_KEYS

    if len(api_keys) > len(form_data.OPENAI_API_BASE_URLS):
        api_keys = api_keys[: len(form_data.OPENAI_API_BASE_URLS)]
    elif len(api_keys) < len(form_data.OPENAI_API_BASE_URLS):
        api_keys = [*api_keys, *([''] * (len(form_data.OPENAI_API_BASE_URLS) - len(api_keys)))]

    valid_keys = set(map(str, range(len(form_data.OPENAI_API_BASE_URLS))))
    api_configs = {key: value for key, value in form_data.OPENAI_API_CONFIGS.items() if key in valid_keys}

    await Config.upsert(
        {
            'openai.enable': form_data.ENABLE_OPENAI_API,
            'openai.api_base_urls': form_data.OPENAI_API_BASE_URLS,
            'openai.api_keys': api_keys,
            'openai.api_configs': api_configs,
        }
    )

    await clear_models_cache(request)

    await publish_event(
        request,
        EVENTS.MODEL_PROVIDER_CONFIG_UPDATED,
        actor=user,
        subject_id='openai',
        subject_type='model.provider_config',
        data={
            'provider': 'openai',
            'enabled': form_data.ENABLE_OPENAI_API,
            'base_url_count': len(form_data.OPENAI_API_BASE_URLS),
        },
    )

    return {
        'ENABLE_OPENAI_API': form_data.ENABLE_OPENAI_API,
        'OPENAI_API_BASE_URLS': form_data.OPENAI_API_BASE_URLS,
        'OPENAI_API_KEYS': api_keys,
        'OPENAI_API_CONFIGS': api_configs,
    }


@router.post('/audio/speech')
async def speech(request: Request, user=Depends(get_verified_user)):
    if user.role != 'admin' and not await has_permission(user.id, 'chat.tts', await Config.get('user.permissions')):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=ERROR_MESSAGES.ACCESS_PROHIBITED,
        )

    idx = None
    try:
        _, api_base_urls, _, _ = await get_openai_runtime_config()
        idx = api_base_urls.index('https://api.openai.com/v1')

        body = await request.body()
        name = hashlib.sha256(body).hexdigest()

        SPEECH_CACHE_DIR = CACHE_DIR / 'audio' / 'speech'
        SPEECH_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        file_path = SPEECH_CACHE_DIR.joinpath(f'{name}.mp3')
        file_body_path = SPEECH_CACHE_DIR.joinpath(f'{name}.json')

        # Check if the file already exists in the cache
        if file_path.is_file():
            return FileResponse(file_path)

        url, key, api_config = await get_openai_connection(idx)

        headers, cookies = await get_headers_and_cookies(request, url, key, api_config, user=user)

        r = None
        try:
            session = await get_session()
            r = await session.post(
                url=f'{url}/audio/speech',
                data=body,
                headers=headers,
                cookies=cookies,
                ssl=AIOHTTP_CLIENT_SESSION_SSL,
            )

            r.raise_for_status()

            async with aiofiles.open(file_path, 'wb') as f:
                async for chunk in r.content.iter_chunked(8192):
                    await f.write(chunk)

            async with aiofiles.open(file_body_path, 'w') as f:
                await f.write(JSONCodec.dumps(JSONCodec.loads(body.decode('utf-8'))))

            # Return the saved file
            return FileResponse(file_path)

        except Exception as e:
            log.exception(e)

            detail = None
            if r is not None:
                try:
                    res = await r.json(loads=JSONCodec.loads)
                    if 'error' in res:
                        detail = f'External: {res["error"]}'
                except Exception:
                    detail = f'External: {e}'

            # LICENSE covers this Open WebUI error identifier.
            # Do not alter, remove, obscure, or replace it except as LICENSE permits:
            # https://docs.openwebui.com/license.
            raise HTTPException(
                status_code=r.status if r else 500,
                detail=detail if detail else 'Open WebUI: Server Connection Error',
            )

    except ValueError:
        raise HTTPException(status_code=401, detail=ERROR_MESSAGES.OPENAI_NOT_FOUND)


async def get_all_models_responses(request: Request, user: UserModel) -> list:
    enable_openai_api, api_base_urls, api_keys, api_configs = await get_openai_runtime_config()
    if not enable_openai_api:
        return []

    num_urls = len(api_base_urls)
    num_keys = len(api_keys)

    if num_keys != num_urls:
        api_keys = await normalize_openai_api_keys(api_base_urls, api_keys)

    request_tasks = []
    for idx, url in enumerate(api_base_urls):
        if (str(idx) not in api_configs) and (url not in api_configs):  # Legacy support
            request_tasks.append(get_models_request(request, url, api_keys[idx], user=user))
        else:
            api_config = api_configs.get(
                str(idx),
                api_configs.get(url, {}),  # Legacy support
            )

            enable = api_config.get('enable', True)
            model_ids = api_config.get('model_ids', [])

            if enable:
                if len(model_ids) == 0:
                    request_tasks.append(get_models_request(request, url, api_keys[idx], user=user, config=api_config))
                else:
                    model_list = {
                        'object': 'list',
                        'data': [
                            {
                                'id': model_id,
                                'name': model_id,
                                'owned_by': 'openai',
                                'openai': {'id': model_id},
                                'urlIdx': idx,
                            }
                            for model_id in model_ids
                        ],
                    }

                    request_tasks.append(asyncio.ensure_future(asyncio.sleep(0, model_list)))
            else:
                request_tasks.append(asyncio.ensure_future(asyncio.sleep(0, None)))

    responses = await asyncio.gather(*request_tasks)

    for idx, response in enumerate(responses):
        if response:
            url = api_base_urls[idx]
            api_config = api_configs.get(
                str(idx),
                api_configs.get(url, {}),  # Legacy support
            )

            connection_type = api_config.get('connection_type', 'external')
            prefix_id = api_config.get('prefix_id', None)
            tags = api_config.get('tags', [])
            provider = api_config.get('provider', '')

            model_list = response if isinstance(response, list) else response.get('data', [])
            if not isinstance(model_list, list):
                # Catch non-list responses
                model_list = []

            for model in model_list:
                # Remove name key if its value is None #16689
                if 'name' in model and model['name'] is None:
                    del model['name']

                if prefix_id:
                    model['id'] = f'{prefix_id}.{model.get("id", model.get("name", ""))}'
                    if model.get('name'):
                        model['name'] = f'{prefix_id}.{model["name"]}'

                if tags:
                    model['tags'] = tags

                if connection_type:
                    model['connection_type'] = connection_type

                if provider:
                    model['provider'] = provider

    log.debug('get_all_models:responses() %s', responses)
    return responses


async def get_filtered_models(models, user, db=None):
    # Filter models based on user access control
    model_ids = [model['id'] for model in models.get('data', [])]
    model_infos = {model_info.id: model_info for model_info in await Models.get_models_by_ids(model_ids, db=db)}
    user_group_ids = {
        group.id for group in await Groups.get_groups_by_member_id(user.id, db=db, include_inherited=True)
    }

    # Batch-fetch accessible resource IDs in a single query instead of N has_access calls
    accessible_model_ids = await AccessGrants.get_accessible_resource_ids(
        user_id=user.id,
        resource_type='model',
        resource_ids=list(model_infos.keys()),
        permission='read',
        user_group_ids=user_group_ids,
        db=db,
    )

    filtered_models = []
    for model in models.get('data', []):
        model_info = model_infos.get(model['id'])
        if model_info:
            if user.id == model_info.user_id or model_info.id in accessible_model_ids:
                filtered_models.append(model)
    return filtered_models


@cached(
    ttl=MODELS_CACHE_TTL,
    # key_builder (not key) is the per-call hook in aiocache 0.12; `key=` is a
    # static key, so a `key=lambda` collapsed every caller to one shared entry.
    key_builder=lambda _func, request, user=None: f'openai_all_models_{user.id}' if user else 'openai_all_models',
)
async def get_all_models(request: Request, user: UserModel) -> dict[str, list]:
    log.info('get_all_models()')

    enable_openai_api, api_base_urls, _, api_configs = await get_openai_runtime_config()
    if not enable_openai_api:
        request.app.state.OPENAI_MODELS = {}
        request.app.state.OPENAI_MODELS_BASE_URLS = []
        return {'data': []}

    responses = await get_all_models_responses(request, user=user)

    def extract_data(response):
        if response and 'data' in response:
            return response['data']
        if isinstance(response, list):
            return response
        return None

    def is_supported_openai_models(model_id):
        return not any(name in model_id for name in _UNSUPPORTED_OPENAI_MODEL_KEYWORDS)

    def get_merged_models(model_lists):
        log.debug('merge_models_lists %s', model_lists)
        models = {}

        for idx, model_list in enumerate(model_lists):
            if model_list is not None and 'error' not in model_list:
                base_url = api_base_urls[idx]
                hostname = urlparse(base_url).hostname if base_url else None
                api_config = api_configs.get(str(idx), api_configs.get(base_url, {}))

                for model in model_list:
                    model_id = model.get('id') or model.get('name')

                    if hostname == 'api.openai.com' and not is_supported_openai_models(model_id):
                        # Skip unwanted OpenAI models
                        continue

                    if model_id and model_id not in models:
                        provider = model.get('provider', '')
                        merged = {
                            **model,
                            'name': model.get('name', model_id),
                            'owned_by': 'openai',
                            'openai': model,
                            'connection_type': model.get('connection_type', 'external'),
                            'provider': provider,
                            'urlIdx': idx,
                        }

                        loaded = get_provider_model_loaded_state(
                            model,
                            provider,
                            manual_model_ids=bool(api_config.get('model_ids')),
                        )
                        if loaded is not None:
                            merged['loaded'] = loaded

                        models[model_id] = merged

        return models

    models = get_merged_models(map(extract_data, responses))
    log.debug('models: %s', models)

    request.app.state.OPENAI_MODELS = models
    # The connection list this snapshot was built from. Every entry carries
    # a 'urlIdx' - an index into THAT list - so once the admin edits the
    # connections (add / remove / reorder) the index can point at a
    # DIFFERENT connection than the one that actually serves the model.
    # Keeping the list next to the snapshot lets the failover resolver
    # resolve the URL instead of trusting the bare index.
    request.app.state.OPENAI_MODELS_BASE_URLS = list(api_base_urls)
    return {'data': list(models.values())}


@router.get('/models')
@router.get('/models/{url_idx}')
async def get_models(request: Request, url_idx: int | None = None, user=Depends(get_verified_user)):
    if url_idx is not None and user.role != 'admin':
        raise HTTPException(status_code=401, detail=ERROR_MESSAGES.ACCESS_PROHIBITED)

    if not await Config.get('openai.enable'):
        raise HTTPException(status_code=503, detail='OpenAI API is disabled')

    models = {
        'data': [],
    }

    if url_idx is None:
        models = await get_all_models(request, user=user)
    else:
        url, key, api_config = await get_openai_connection(url_idx)

        r = None
        async with aiohttp.ClientSession(
            trust_env=True,
            timeout=_MODEL_LIST_TIMEOUT,
            middlewares=(sign_aws_request,),
        ) as session:
            try:
                headers, cookies = await get_headers_and_cookies(request, url, key, api_config, user=user)

                if api_config.get('azure') or api_config.get('provider') == 'azure':
                    models = {
                        'data': api_config.get('model_ids', []) or [],
                        'object': 'list',
                    }
                elif is_anthropic_url(url):
                    models = await get_anthropic_models(url, key, user=user)
                    if models is None:
                        raise Exception('Failed to connect to Anthropic API')
                else:
                    async with session.get(
                        f'{url}/models',
                        headers=headers,
                        cookies=cookies,
                        ssl=AIOHTTP_CLIENT_SESSION_SSL,
                    ) as r:
                        if r.status != 200:
                            error_detail = f'HTTP Error: {r.status}'
                            try:
                                res = await r.json(loads=JSONCodec.loads)
                                if 'error' in res:
                                    error_detail = f'External Error: {res["error"]}'
                            except Exception:
                                pass
                            raise Exception(error_detail)

                        response_data = await r.json(loads=JSONCodec.loads)

                        if 'api.openai.com' in url:
                            response_data['data'] = [
                                model
                                for model in response_data.get('data', [])
                                if not any(name in model['id'] for name in _UNSUPPORTED_OPENAI_MODEL_KEYWORDS)
                            ]

                        models = response_data
            except aiohttp.ClientError as e:
                # ClientError covers all aiohttp requests issues
                log.exception(f'Client error: {str(e)}')
                # LICENSE covers this Open WebUI error identifier.
                # Do not alter, remove, obscure, or replace it except as LICENSE permits:
                # https://docs.openwebui.com/license.
                raise HTTPException(status_code=500, detail='Open WebUI: Server Connection Error')
            except Exception as e:
                log.exception(f'Unexpected error: {e}')
                error_detail = f'Unexpected error: {str(e)}'
                raise HTTPException(status_code=500, detail=error_detail)

    if user.role == 'user' and not BYPASS_MODEL_ACCESS_CONTROL:
        models['data'] = await get_filtered_models(models, user)

    return models


class ProviderModelOperationForm(BaseModel):
    model: str
    model_config = ConfigDict(extra='allow')


@router.get('/models/{url_idx}/catalog')
async def get_provider_model_catalog(request: Request, url_idx: int, user=Depends(get_admin_user)):
    return await send_model_management_request(request, url_idx, 'list', user=user)


@router.post('/models/{url_idx}/download')
async def download_provider_model(
    request: Request,
    url_idx: int,
    form_data: ProviderModelOperationForm,
    user=Depends(get_admin_user),
):
    root_url, _, api_config, provider = await get_model_management_connection(url_idx)
    payload = form_data.model_dump(exclude_none=True)
    payload['model'] = strip_provider_model_prefix(payload['model'], api_config.get('prefix_id'))

    result = await send_model_management_request(request, url_idx, 'download', 'POST', payload, user=user)
    await clear_models_cache(request)
    await publish_event(
        request,
        EVENTS.MODEL_PROVIDER_MODEL_CREATED,
        actor=user,
        subject_id=payload['model'],
        data={'provider': provider, 'url_idx': url_idx, 'base_url': root_url},
    )
    return result


@router.get('/models/{url_idx}/download/status/{job_id}')
async def get_provider_model_download_status(
    request: Request,
    url_idx: int,
    job_id: str,
    user=Depends(get_admin_user),
):
    return await send_model_management_request(
        request,
        url_idx,
        'download_status',
        path_params={'job_id': job_id},
        user=user,
    )


@router.post('/models/{url_idx}/load')
async def load_provider_model(
    request: Request,
    url_idx: int,
    form_data: ProviderModelOperationForm,
    user=Depends(get_admin_user),
):
    _, _, api_config, _ = await get_model_management_connection(url_idx)
    payload = form_data.model_dump(exclude_none=True)
    payload['model'] = strip_provider_model_prefix(payload['model'], api_config.get('prefix_id'))

    result = await send_model_management_request(request, url_idx, 'load', 'POST', payload, user=user)
    await clear_models_cache(request)
    return result


@router.post('/models/{url_idx}/unload')
async def unload_provider_model(
    request: Request,
    url_idx: int,
    form_data: ProviderModelOperationForm,
    user=Depends(get_admin_user),
):
    _, _, api_config, _ = await get_model_management_connection(url_idx)
    payload = form_data.model_dump(exclude_none=True)
    payload['model'] = strip_provider_model_prefix(payload['model'], api_config.get('prefix_id'))

    result = await send_model_management_request(request, url_idx, 'unload', 'POST', payload, user=user)
    await clear_models_cache(request)
    return result


@router.get('/models/{url_idx}/sse')
async def stream_provider_model_events(request: Request, url_idx: int, user=Depends(get_admin_user)):
    return await send_model_management_request(request, url_idx, 'sse', stream=True, user=user)


@router.delete('/models/{url_idx}')
async def delete_provider_model(
    request: Request,
    url_idx: int,
    model: str,
    user=Depends(get_admin_user),
):
    root_url, _, api_config, provider = await get_model_management_connection(url_idx)
    actual_model = strip_provider_model_prefix(model, api_config.get('prefix_id'))

    result = await send_model_management_request(
        request,
        url_idx,
        'delete',
        'DELETE',
        query={'model': actual_model},
        user=user,
    )
    await clear_models_cache(request)
    await publish_event(
        request,
        EVENTS.MODEL_PROVIDER_MODEL_DELETED,
        actor=user,
        subject_id=actual_model,
        data={'provider': provider, 'url_idx': url_idx, 'base_url': root_url},
    )
    return result


class ConnectionVerificationForm(BaseModel):
    url: str
    key: str

    config: dict | None = None


@router.get('/health')
async def get_provider_health(request: Request, user=Depends(get_verified_user)):
    """Return the current health snapshot for configured OpenAI connections.

    Used by the UI for status dots. Available to verified users (not just
    admins) because any user may need to see if the model they're chatting
    with is currently reachable.
    """
    from open_webui.utils.provider_health import snapshot_provider_health

    return snapshot_provider_health(request.app)


@router.post('/verify')
async def verify_connection(
    request: Request,
    form_data: ConnectionVerificationForm,
    user=Depends(get_admin_user),
):
    url = form_data.url
    key = form_data.key

    api_config = form_data.config or {}

    async with aiohttp.ClientSession(
        trust_env=True,
        timeout=_MODEL_LIST_TIMEOUT,
        middlewares=(sign_aws_request,),
    ) as session:
        try:
            headers, cookies = await get_headers_and_cookies(request, url, key, api_config, user=user)

            if api_config.get('azure') or api_config.get('provider') == 'azure':
                # Only set api-key header if not using Azure Entra ID authentication
                auth_type = api_config.get('auth_type', 'bearer')
                if auth_type not in ('azure_ad', 'microsoft_entra_id'):
                    headers['api-key'] = key

                # Azure v1 format: base URL already ends with /openai/v1,
                # use standard /models endpoint without api-version.
                is_azure_v1 = bool(re.search(r'/openai/v1(?:/|$)', url))

                if is_azure_v1:
                    verify_url = f'{url.rstrip("/")}/models'
                else:
                    api_version = api_config.get('api_version', '') or '2023-03-15-preview'
                    verify_url = f'{url}/openai/models?api-version={api_version}'

                async with session.get(
                    url=verify_url,
                    headers=headers,
                    cookies=cookies,
                    ssl=AIOHTTP_CLIENT_SESSION_SSL,
                ) as r:
                    try:
                        response_data = await r.json(loads=JSONCodec.loads)
                    except Exception:
                        response_data = await r.text()

                    if r.status != 200:
                        if isinstance(response_data, (dict, list)):
                            return JSONResponse(status_code=r.status, content=response_data)
                        else:
                            return PlainTextResponse(status_code=r.status, content=response_data)

                    return response_data
            elif is_anthropic_url(url):
                result = await get_anthropic_models(url, key)
                if result is None:
                    raise HTTPException(status_code=500, detail=ERROR_MESSAGES.SERVER_CONNECTION_ERROR)
                if 'error' in result:
                    raise HTTPException(status_code=500, detail=result['error'])
                return result
            else:
                async with session.get(
                    f'{url}/models',
                    headers=headers,
                    cookies=cookies,
                    ssl=AIOHTTP_CLIENT_SESSION_SSL,
                ) as r:
                    try:
                        response_data = await r.json(loads=JSONCodec.loads)
                    except Exception:
                        response_data = await r.text()

                    if r.status != 200:
                        if isinstance(response_data, (dict, list)):
                            return JSONResponse(status_code=r.status, content=response_data)
                        else:
                            return PlainTextResponse(status_code=r.status, content=response_data)

                    return response_data

        except aiohttp.ClientError as e:
            # ClientError covers all aiohttp requests issues
            log.exception(f'Client error: {str(e)}')
            raise HTTPException(status_code=500, detail=ERROR_MESSAGES.SERVER_CONNECTION_ERROR)
        except Exception as e:
            log.exception(f'Unexpected error: {e}')
            raise HTTPException(status_code=500, detail=ERROR_MESSAGES.SERVER_CONNECTION_ERROR)


def get_azure_allowed_params(api_version: str) -> set[str]:
    allowed_params = {
        'messages',
        'temperature',
        'role',
        'content',
        'contentPart',
        'contentPartImage',
        'enhancements',
        'dataSources',
        'n',
        'stream',
        'stop',
        'max_tokens',
        'presence_penalty',
        'frequency_penalty',
        'logit_bias',
        'user',
        'function_call',
        'functions',
        'tools',
        'tool_choice',
        'top_p',
        'log_probs',
        'top_logprobs',
        'response_format',
        'seed',
        'max_completion_tokens',
        'reasoning_effort',
    }

    try:
        if api_version >= '2024-09-01-preview':
            allowed_params.add('stream_options')
    except ValueError:
        log.debug('Invalid API version %s for Azure OpenAI. Defaulting to allowed parameters.', api_version)

    return allowed_params


def is_openai_new_model(model: str) -> bool:
    # Amazon Bedrock ids carry a provider prefix, e.g. us.openai.gpt-6-sol
    model_lower = re.sub(r'^(?:[a-z-]+\.)?openai\.', '', model.lower())
    # o-series models (o1, o3, o4, o5, ...)
    if re.match(r'^o\d+', model_lower):
        return True
    # gpt-N where N >= 5 (gpt-5, gpt-5.2, gpt-6, ...)
    m = re.match(r'^gpt-(\d+)', model_lower)
    if m and int(m.group(1)) >= 5:
        return True
    return False


def _sanitize_model_for_url(model: str) -> str:
    """Sanitize a model name before interpolating it into a URL path.

    Rejects path traversal attempts (../, /, \\) and percent-encodes
    the name so it is safe to use as a single URL path segment
    (e.g. Azure deployment name).
    """
    if not model or '..' in model or '/' in model or '\\' in model:
        raise HTTPException(
            status_code=400,
            detail='Invalid model name: must not be empty or contain path separators or traversal sequences',
        )
    return quote(model, safe='')


def convert_to_azure_payload(url, payload: dict, api_version: str):
    model = payload.get('model', '')

    # Filter allowed parameters based on Azure OpenAI API
    allowed_params = get_azure_allowed_params(api_version)

    # Special handling for o-series models
    if is_openai_new_model(model):
        # Convert max_tokens to max_completion_tokens for o-series models
        if 'max_tokens' in payload:
            payload['max_completion_tokens'] = payload['max_tokens']
            del payload['max_tokens']

        # Remove temperature if not 1 for o-series models
        if 'temperature' in payload and payload['temperature'] != 1:
            log.debug(
                'Removing temperature parameter for o-series model %s as only default value (1) is supported', model
            )
            del payload['temperature']

    # Filter out unsupported parameters
    payload = {k: v for k, v in payload.items() if k in allowed_params}

    # Sanitize model name to prevent path traversal in the deployment URL
    model = _sanitize_model_for_url(model)

    url = f'{url}/openai/deployments/{model}'
    return url, payload


# Fields accepted by the Responses API for each input item type.
RESPONSES_ALLOWED_FIELDS: dict[str, set[str]] = {
    'message': {'type', 'role', 'content'},
    'function_call': {'type', 'call_id', 'name', 'arguments', 'id'},
    'function_call_output': {'type', 'call_id', 'output'},
    'reasoning': {'type', 'id', 'summary', 'encrypted_content', 'content'},
}


def _normalize_stored_item(item: dict) -> dict:
    """Keep replayable fields for known output item types.

    Stored items also contain UI bookkeeping and output-only metadata.
    In particular, Azure rejects ``status`` on reasoning input items.
    """
    item_type = item.get('type', '')
    allowed = RESPONSES_ALLOWED_FIELDS.get(item_type)
    if allowed is None:
        # Unknown type — pass through as-is for provider extensions.
        return item
    if item_type == 'function_call':
        item = {**item, **get_provider_function(item)}
    return {k: v for k, v in item.items() if k in allowed}


def convert_to_responses_payload(payload: dict) -> dict:
    """
    Convert Chat Completions payload to Responses API format.

    Chat Completions: { messages: [{role, content}], ... }
    Responses API: { input: [{type: "message", role, content: [...]}] }
    """
    messages = payload.pop('messages', [])

    input_items = []

    for msg in messages:
        role = msg.get('role', 'user')
        content = msg.get('content', '')

        # Check for stored output items (from previous Responses API turn)
        stored_output = msg.get('output')
        if stored_output and isinstance(stored_output, list):
            input_items.extend(_normalize_stored_item(item) for item in merge_tool_call_batches(stored_output))
            continue

        # Newer OpenAI models never prompt-cache top-level instructions.
        if role == 'system':
            role = 'developer'

        # Reasoning items go back in front of the message or tool calls they led to.
        if role == 'assistant':
            input_items.extend(_normalize_stored_item(item) for item in msg.get('reasoning_items') or [])

        # Handle assistant messages with tool_calls (from convert_output_to_messages)
        if role == 'assistant' and msg.get('tool_calls'):
            # Add text content as message if present
            if content:
                text = (
                    content
                    if isinstance(content, str)
                    else '\n'.join(p.get('text', '') for p in content if p.get('type') == 'text')
                )
                if text.strip():
                    input_items.append(
                        {
                            'type': 'message',
                            'role': 'assistant',
                            'content': [{'type': 'output_text', 'text': text}],
                        }
                    )
            # Convert each tool_call to a function_call input item
            for tool_call in msg['tool_calls']:
                func = tool_call.get('function', {})
                input_items.append(
                    {
                        'type': 'function_call',
                        'call_id': tool_call.get('id', ''),
                        'name': func.get('name', ''),
                        'arguments': func.get('arguments', '{}'),
                    }
                )
            continue

        # Handle tool result messages
        if role == 'tool':
            input_items.append(
                {
                    'type': 'function_call_output',
                    'call_id': msg.get('tool_call_id', ''),
                    'output': msg.get('content', ''),
                }
            )
            continue

        # Convert content format
        text_type = 'output_text' if role == 'assistant' else 'input_text'

        if isinstance(content, str):
            content_parts = [{'type': text_type, 'text': content}]
        elif isinstance(content, list):
            content_parts = []
            for part in content:
                if part.get('type') == 'text':
                    content_parts.append({'type': text_type, 'text': part.get('text', '')})
                elif part.get('type') == 'image_url':
                    url_data = part.get('image_url', {})
                    if isinstance(url_data, dict):
                        url = url_data.get('url', '')
                        detail = url_data.get('detail') or 'auto'
                    else:
                        url = url_data if isinstance(url_data, str) else ''
                        detail = 'auto'
                    content_parts.append({'type': 'input_image', 'image_url': url, 'detail': detail})
                elif part.get('type') == 'file':
                    # OpenAI-compatible proxy path only. Open WebUI attachments are handled
                    # separately via metadata.files/RAG and must not be converted here.
                    file = part.get('file')
                    if isinstance(file, dict):
                        file_part = {k: file[k] for k in ('file_id', 'file_data', 'filename') if k in file}
                        if 'file_id' in file_part or 'file_data' in file_part:
                            content_parts.append({'type': 'input_file', **file_part})
        else:
            content_parts = [{'type': text_type, 'text': str(content)}]

        input_items.append({'type': 'message', 'role': role, 'content': content_parts})

    responses_payload = {**payload, 'input': input_items}

    # Forward previous_response_id when the middleware has set it
    # (only used when ENABLE_RESPONSES_API_STATEFUL is enabled).
    previous_response_id = responses_payload.pop('previous_response_id', None)
    if previous_response_id:
        responses_payload['previous_response_id'] = previous_response_id

    if 'max_tokens' in responses_payload:
        responses_payload['max_output_tokens'] = responses_payload.pop('max_tokens')

    if 'max_completion_tokens' in responses_payload:
        responses_payload['max_output_tokens'] = responses_payload.pop('max_completion_tokens')

    # Remove Chat Completions-only parameters not supported by the Responses API
    for unsupported_key in (
        'stream_options',
        'logit_bias',
        'frequency_penalty',
        'presence_penalty',
        'stop',
    ):
        responses_payload.pop(unsupported_key, None)

    # Convert Chat Completions tools format to Responses API format
    # Chat Completions: {"type": "function", "function": {"name": ..., "description": ..., "parameters": ...}}
    # Responses API:    {"type": "function", "name": ..., "description": ..., "parameters": ...}
    if 'tools' in responses_payload and isinstance(responses_payload['tools'], list):
        converted_tools = []
        for tool in responses_payload['tools']:
            if isinstance(tool, dict) and 'function' in tool:
                func = tool['function']
                converted_tool = {'type': tool.get('type', 'function')}
                if isinstance(func, dict):
                    converted_tool['name'] = func.get('name', '')
                    if 'description' in func:
                        converted_tool['description'] = func['description']
                    if 'parameters' in func:
                        converted_tool['parameters'] = func['parameters']
                    # Responses defaults strict to true, Chat Completions to false
                    converted_tool['strict'] = func.get('strict', False)
                converted_tools.append(converted_tool)
            else:
                # Already in correct format or unknown format, pass through
                converted_tools.append(tool)
        responses_payload['tools'] = converted_tools

    # Responses API expects a forced function choice as {"type": "function", "name": ...}
    tool_choice = responses_payload.get('tool_choice')
    if isinstance(tool_choice, dict) and isinstance(tool_choice.get('function'), dict):
        responses_payload['tool_choice'] = {'type': 'function', 'name': tool_choice['function'].get('name', '')}

    return responses_payload


def convert_responses_result(response: dict) -> dict:
    """
    Convert non-streaming Responses API result to Chat Completions format.

    Extracts text and function calls from output items so all downstream consumers
    (frontend tasks, get_content_from_response) work without modification.
    """
    output_items = response.get('output', [])

    content = ''
    refusal = ''
    tool_calls = []
    for item in output_items:
        if item.get('type') == 'message':
            for part in item.get('content', []):
                if part.get('type') == 'output_text':
                    content += part.get('text', '')
                elif part.get('type') == 'refusal':
                    refusal += part.get('refusal', '')
        elif item.get('type') == 'function_call':
            arguments = item.get('arguments', '{}')
            if not isinstance(arguments, str):
                arguments = JSONCodec.dumps(arguments)
            tool_calls.append(
                {
                    'id': item.get('call_id', ''),
                    'type': 'function',
                    'function': {
                        'name': item.get('name', ''),
                        'arguments': arguments,
                    },
                }
            )

    return {
        'id': response.get('id', ''),
        'object': 'chat.completion',
        'created': response.get('created_at') or int(time.time()),
        'model': response.get('model', ''),
        'choices': [
            {
                'index': 0,
                'message': {
                    'role': 'assistant',
                    'content': content,
                    **({'refusal': refusal} if refusal else {}),
                    **({'tool_calls': tool_calls} if tool_calls else {}),
                },
                'finish_reason': get_responses_finish_reason(response, bool(tool_calls)),
            }
        ],
        'usage': convert_responses_usage_to_chat_completions(response.get('usage')) or None,
    }


@router.post('/chat/completions')
async def generate_chat_completion(
    request: Request,
    form_data: dict,
    user=Depends(get_verified_user),
):
    # Used by the API token-usage recorder (see below). Captured at
    # handler entry so the post-flight `duration_ms` is the full
    # wall-time of the upstream call.
    _req_started = time.monotonic()

    if not await Config.get('openai.enable'):
        raise HTTPException(status_code=503, detail='OpenAI API is disabled')

    # Token-cap pre-flight (shared with embeddings/responses — see
    # _enforce_token_caps). Runs BEFORE `payload = {**form_data}` below,
    # so it reads from `form_data` directly (review finding B1 — the
    # original inline block referenced `payload` before its first
    # assignment and UnboundLocalError'd every request).
    from open_webui.utils.token_recorder import count_request_tokens

    _prompt_estimate = count_request_tokens(form_data.get('messages'), form_data.get('model'))
    _token_cap_targets = await _enforce_token_caps(request, user, form_data.get('model'), _prompt_estimate)

    # NOTE: We intentionally do NOT use Depends(get_async_session) here.
    # Database operations (get_model_by_id, AccessGrants.has_access) manage their own short-lived sessions.
    # This prevents holding a connection during the entire LLM call (30-60+ seconds),
    # which would exhaust the connection pool under concurrent load.

    # Let DB helpers own short-lived sessions so remote calls and streams do not hold pool connections.

    # bypass_filter and bypass_system_prompt are read from request.state to prevent
    # external clients from setting them via query parameter. Only internal
    # server-side callers (e.g. utils/chat.py) should set
    # request.state.bypass_filter / request.state.bypass_system_prompt = True.
    bypass_filter = getattr(request.state, 'bypass_filter', False)
    if BYPASS_MODEL_ACCESS_CONTROL:
        bypass_filter = True
    bypass_system_prompt = getattr(request.state, 'bypass_system_prompt', False)

    payload = {**form_data}
    metadata = payload.pop('metadata', None)

    model_id = form_data.get('model')
    set_audit_model(model_id)
    model_info = await Models.get_model_by_id(model_id)
    # The user's own connection, reached through their Tether. Only they can resolve it.
    tether_model = None if model_info else await get_tether_model(request, user, model_id)

    # Check model info and override the payload
    if model_info:
        if model_info.base_model_id:
            base_model_id = (
                request.base_model_id if hasattr(request, 'base_model_id') else model_info.base_model_id
            )  # Use request's base_model_id if available
            payload['model'] = base_model_id
            model_id = base_model_id

        params = model_info.params.model_dump()

        if params:
            system = params.pop('system', None)

            payload = apply_model_params_to_body_openai(params, payload)
            if not bypass_system_prompt:
                payload = await apply_system_prompt_to_body(system, payload, metadata, user)

        await check_model_access(user, model_info, bypass_filter)
    elif tether_model is None:
        await check_model_access(user, None, bypass_filter)

    # Failover: the frontend sets this header when a previous attempt failed
    # so we skip the providers it already tried on the retry.
    skip_header = request.headers.get('X-Skip-Provider-URLs', '')
    skip_urls = [u.strip() for u in skip_header.split(',') if u.strip()]

    # Upstream v0.13.5: the user's own model, reached through their Tether.
    # It has no provider URL of ours - the relay adds the key and talks to the
    # device directly - so it bypasses the failover resolver and the capacity
    # queue and is dispatched as a single candidate.
    relay = None
    if tether_model is not None:
        candidates = [
            ProviderCandidate(
                url=tether_model['base_url'],
                url_idx=-1,
                key='',
                model_name=model_id,
                api_config={},
            )
        ]
        relay = RelayClient(user.id, tether_model['service'])
    else:
        # Populate OPENAI_MODELS cache once so the legacy resolver path works.
        if not request.app.state.OPENAI_MODELS:
            await get_all_models(request, user=user)

        health_cache = getattr(request.app.state, 'PROVIDER_HEALTH', None)
        candidates = await resolve_failover_candidates(
            request=request,
            model_info=model_info,
            payload=payload,
            skip_urls=skip_urls,
            health_cache=health_cache,
        )

        # If the legacy resolver found nothing (model not in cache), refresh and retry.
        if not candidates:
            await get_all_models(request, user=user)
            candidates = await resolve_failover_candidates(
                request=request,
                model_info=model_info,
                payload=payload,
                skip_urls=skip_urls,
                health_cache=health_cache,
            )

        if not candidates:
            raise HTTPException(
                status_code=404,
                detail=ERROR_MESSAGES.MODEL_NOT_FOUND(),
            )

        # Fork: failover capacity queue. When every candidate is limited
        # (max_concurrent set) and already at that limit, the request joins a
        # short waiter queue — depth shared across all uvicorn workers via
        # Redis (in-process fallback when Redis is unavailable) — and claims a
        # slot via the provider_inflight semaphore instead of firing into a
        # saturated provider. On queue success the claimed candidate comes
        # back pre_claimed so _try_provider_candidate doesn't double-increment.
        # Background tasks are exempt: title/tags/emoji/follow-up/query/
        # autocomplete/MoA/tool function-calling all funnel through here with
        # metadata.task set, and a single tool-using chat can serially occupy
        # several of those task slots — queueing them would let a request
        # deadlock against the very capacity it is holding.
        if not (metadata and metadata.get('task')):
            _failover_queue_cfg = await Config.get_many(
                'chat.failover_queue.max_queue_length',
                'chat.failover_queue.poll_interval_seconds',
                'chat.failover_queue.full_message',
            )
            candidates = await acquire_capacity_or_queue(
                request,
                candidates,
                model_info=model_info,
                payload=payload,
                skip_urls=skip_urls,
                health_cache=health_cache,
                max_queue_length=_failover_queue_cfg.get('chat.failover_queue.max_queue_length', 10),
                poll_interval_seconds=_failover_queue_cfg.get('chat.failover_queue.poll_interval_seconds', 2.0),
                full_message=_failover_queue_cfg.get('chat.failover_queue.full_message')
                or 'LLM Load is at maximum capacity right now, retry in 30 seconds',
            )

    last_error: Optional[RetryableProviderError] = None
    for i, candidate in enumerate(candidates):
        is_last = i == len(candidates) - 1
        try:
            result = await _try_provider_candidate(
                request=request,
                candidate=candidate,
                payload=payload,
                metadata=metadata,
                user=user,
                relay=relay,
            )
            # Record API token usage + tick the cap counters. Non-streaming
            # paths complete both here; streaming paths defer to when the
            # body actually drains via _track_stream_usage_and_caps
            # (review finding B5 — the previous code recorded nothing for
            # streams because a StreamingResponse is not a dict).
            if hasattr(result, 'body_iterator'):
                result.body_iterator = _track_stream_usage_and_caps(
                    result.body_iterator,
                    request=request,
                    user=user,
                    model_id=(payload.get('model') or 'unknown'),
                    endpoint='chat',
                    started=_req_started,
                    prompt_estimate=_prompt_estimate,
                    cap_targets=_token_cap_targets,
                )
            else:
                _record_api_token_usage(
                    request,
                    user=user,
                    result_or_data=result,
                    endpoint='chat',
                    duration_ms=int((time.monotonic() - _req_started) * 1000),
                    prompt_estimate=_prompt_estimate,
                )
                # Post-flight cap increment: tick the counters for every
                # applicable target by the upstream's total_tokens. The
                # check above already enforced the cap pre-flight; this
                # just brings the counters in line with the actual usage.
                try:
                    _usage = (result.get('usage') if isinstance(result, dict) else None) or {}
                    _post_total = (
                        int(_usage.get('total_tokens') or 0)
                        or (int(_usage.get('prompt_tokens') or 0) + int(_usage.get('completion_tokens') or 0))
                        or _prompt_estimate
                    )
                    if _post_total > 0 and _token_cap_targets:
                        from open_webui.utils.token_caps import TokenCaps as _TrackerSingleton

                        await _TrackerSingleton.record(request.app.state, _token_cap_targets, _post_total)
                except Exception as _cap_exc:
                    log.debug('cap post-flight record skipped: %s', _cap_exc)
            return result
        except RetryableProviderError as rpe:
            last_error = rpe
            log.info(
                'Failover: provider %s failed (%s); %s',
                rpe.provider_url,
                rpe.status_code,
                'no more candidates' if is_last else 'trying next candidate',
            )
            _record_provider_failure(request, rpe)
            if is_last:
                raise HTTPException(
                    status_code=rpe.status_code or 502,
                    detail=rpe.detail or ERROR_MESSAGES.SERVER_CONNECTION_ERROR,
                )
            continue

    # Unreachable — the loop either returns, raises, or continues.
    raise HTTPException(
        status_code=last_error.status_code if last_error else 500,
        detail=last_error.detail if last_error else ERROR_MESSAGES.SERVER_CONNECTION_ERROR,
    )


# The provider's error body is all the user gets to see when every candidate
# failed, so it is kept as small as the flat string it used to be.
_PROVIDER_DETAIL_MAX_CHARS = 500


async def _decode_provider_body(response) -> Union[dict, list, str, None]:
    """Decode a provider response body, tolerating a wrong/missing Content-Type.

    aiohttp's ``resp.json()`` refuses to decode anything that is not
    ``application/json`` and raises ``ContentTypeError`` instead. Some
    providers answer a JSON error payload with a blank or ``text/plain``
    Content-Type (z.ai does), which used to be logged as an application error
    and then handed on as an opaque string.

    The body is authoritative: decode it as JSON whenever it parses and keep
    the raw text only when it really is not JSON.
    """
    content_type = response.headers.get('Content-Type', '')
    body = await response.text()
    if not body.strip():
        # Same as ``resp.json()`` on an empty body.
        return None
    try:
        decoded = JSONCodec.loads(body)
    except ValueError:
        log.debug(
            'Provider %s returned a body that is not JSON (Content-Type %r); keeping it as text',
            # Upstream v0.13.5's Tether relay response has no ``url`` attribute.
            getattr(response, 'url', ''),
            content_type,
        )
        return body
    if 'json' not in content_type.lower():
        log.debug(
            'Provider %s returned a JSON body with an unexpected Content-Type %r; parsed it anyway',
            getattr(response, 'url', ''),
            content_type,
        )
    return decoded


def _provider_error_detail(body: Union[dict, list, str, None]) -> Union[str, dict, list]:
    """Shape a decoded provider body into the ``detail`` of a provider failure.

    A JSON body stays structured, so the failure detail is a parsed object
    instead of a JSON string embedded in a string. Anything else stays text.
    Both are bounded to ``_PROVIDER_DETAIL_MAX_CHARS`` so a huge upstream
    payload cannot flood the client or the provider-health cache.
    """
    if body is None:
        return ''
    if isinstance(body, str):
        return body[:_PROVIDER_DETAIL_MAX_CHARS]
    try:
        serialized = JSONCodec.dumps(body)
    except (TypeError, ValueError):
        return str(body)[:_PROVIDER_DETAIL_MAX_CHARS]
    if len(serialized) > _PROVIDER_DETAIL_MAX_CHARS:
        return serialized[:_PROVIDER_DETAIL_MAX_CHARS]
    return body


async def _try_provider_candidate(
    request: Request,
    candidate: ProviderCandidate,
    payload: dict,
    metadata: Optional[dict],
    user,
    relay: Optional[RelayClient] = None,
):
    """Run the chat-completion request against a single provider candidate.

    Returns the response (dict / StreamingResponse / JSONResponse / PlainTextResponse)
    on success. Raises ``RetryableProviderError`` when the failure looks
    transient so the outer loop can try the next candidate.

    This mirrors what the original single-provider handler did end-to-end
    (Azure-v1/legacy, Responses API, reasoning models, logit_bias, pipeline
    user-info, SSE vs JSON response shapes) but parameterised by ``candidate``
    so each retry can target a different URL/model.

    ``relay`` is upstream v0.13.5's Tether transport: when set, the request
    goes through the relay client instead of the shared session pool and the
    relay is closed together with the response. The relay response has no
    aiohttp read window, so the failover buffer window does not apply to it.
    """
    attempt_payload = {**payload}
    attempt_payload['model'] = candidate.model_name

    url = candidate.url
    key = candidate.key
    api_config = candidate.api_config

    # Capacity accounting: mark this request as in-flight against the
    # provider BEFORE anything else, so the resolver's capacity tier (and any
    # concurrent resolution) sees it. Decremented in the finally below for
    # non-streaming paths, or when the streaming body completes via the
    # tracked wrapper (a bare finally would fire the moment the
    # StreamingResponse object is *returned*, not when the stream drains).
    #
    # Pre-claimed candidates are the exception: the failover capacity queue
    # already reserved this provider's slot (its wait loop pre-incremented
    # provider_inflight to claim it), so incrementing here would
    # double-count one request. Skip the increment but KEEP the release —
    # the queue's claim pairs with this request's completion.
    #
    # A Tether candidate is skipped entirely: the device connection is the
    # user's own, not a provider of ours, so there is no provider URL whose
    # capacity we would be accounting against.
    counts_against_capacity = relay is None
    if counts_against_capacity and not getattr(candidate, 'pre_claimed', False):
        await provider_inflight.increment(request.app.state, url)
    inflight_released = False

    async def _release_inflight_once() -> None:
        nonlocal inflight_released
        if not inflight_released and counts_against_capacity:
            inflight_released = True
            await provider_inflight.decrement(request.app.state, url)

    if candidate.prefix_id:
        attempt_payload['model'] = strip_provider_model_prefix(attempt_payload['model'], candidate.prefix_id)

    # Pipeline user-info injection: only when the model at THIS provider is a
    # pipeline. Sending the user-dict to a plain OpenAI endpoint would break
    # them (they expect a string for ``user``).
    models_state = request.app.state.OPENAI_MODELS or {}
    cache_entry = models_state.get(candidate.model_name)
    # The candidate is routed by URL - it follows the connection the model
    # snapshot recorded for this model, even after the connection list has
    # been reordered - so it is always the connection the snapshot recorded.
    # The old `cache_entry.get('urlIdx') == idx` guard compared the snapshot's
    # index with the candidate's own index, which was the SAME value (the
    # candidate's url_idx came from that very entry) and therefore never
    # filtered anything. It is not repeated here: with the candidate routed
    # by URL the two indices legitimately differ once the list is edited, and
    # comparing them would silently drop the injection for a real pipeline.
    if cache_entry and cache_entry.get('pipeline'):
        attempt_payload['user'] = {
            'name': user.name,
            'id': user.id,
            'email': user.email,
            'role': user.role,
        }

    # Reasoning-model / OpenAI-new-model handling
    if is_openai_new_model(attempt_payload['model']):
        attempt_payload = openai_reasoning_model_handler(attempt_payload)
    elif 'api.openai.com' not in url:
        if 'max_completion_tokens' in attempt_payload:
            attempt_payload['max_tokens'] = attempt_payload['max_completion_tokens']
            del attempt_payload['max_completion_tokens']

    if 'max_tokens' in attempt_payload and 'max_completion_tokens' in attempt_payload:
        del attempt_payload['max_tokens']

    if 'logit_bias' in attempt_payload and attempt_payload['logit_bias']:
        logit_bias = convert_logit_bias_input_to_json(attempt_payload['logit_bias'])
        if logit_bias:
            attempt_payload['logit_bias'] = JSONCodec.loads(logit_bias)

    headers, cookies = await get_headers_and_cookies(request, url, key, api_config, metadata, user=user)
    is_responses = api_config.get('api_type') == 'responses'

    # Explicit continuation keeps llama.cpp from echoing the prefill in streamed replies.
    if (
        api_config.get('provider') == 'llama.cpp'
        # These flags apply to Chat Completions, not the Responses API.
        and not is_responses
        # The frontend sends this ID when the user clicks Continue.
        and (metadata or {}).get('assistant_message_id')
        # Tool follow-ups retain the metadata but must start a new assistant turn.
        and payload.get('messages')
        and payload['messages'][-1].get('role') == 'assistant'
    ):
        payload['continue_final_message'] = True
        payload['add_generation_prompt'] = False

    if api_config.get('azure') or api_config.get('provider') == 'azure':
        # Only set api-key header if not using Azure Entra ID authentication
        auth_type = api_config.get('auth_type', 'bearer')
        if auth_type not in ('azure_ad', 'microsoft_entra_id'):
            headers['api-key'] = key
        is_azure_v1 = bool(re.search(r'/openai/v1(?:/|$)', url))
        if is_azure_v1:
            if is_responses:
                attempt_payload = convert_to_responses_payload(attempt_payload)
                request_url = f'{url.rstrip("/")}/responses'
            else:
                request_url = f'{url.rstrip("/")}/chat/completions'
        else:
            api_version = api_config.get('api_version', '2023-03-15-preview')
            request_url, attempt_payload = convert_to_azure_payload(url, attempt_payload, api_version)
            headers['api-version'] = api_version
            if is_responses:
                attempt_payload = convert_to_responses_payload(attempt_payload)
                request_url = f'{request_url}/responses?api-version={api_version}'
            else:
                request_url = f'{request_url}/chat/completions?api-version={api_version}'
    else:
        if is_responses:
            attempt_payload = convert_to_responses_payload(attempt_payload)
            request_url = f'{url}/responses'
        else:
            request_url = f'{url}/chat/completions'
    requested_model = attempt_payload.get('model')

    # Chat Completions can't handle image parts in tool messages; collapse to text.
    if not is_responses and 'messages' in attempt_payload:
        for message in attempt_payload['messages']:
            # Responses reasoning items mean nothing to a Chat Completions provider.
            message.pop('reasoning_items', None)
            if message.get('role') == 'tool' and isinstance(message.get('content'), list):
                parts = message['content']
                text = ''.join(part.get('text', '') for part in parts if part.get('type') in ('input_text', 'text'))
                cache_control = next(
                    (part['cache_control'] for part in reversed(parts) if part.get('cache_control')), None
                )
                # Prompt-cache markers only work on a content block, so keep the text as one
                message['content'] = (
                    [{'type': 'text', 'text': text, 'cache_control': cache_control}] if cache_control and text else text
                )

    is_streaming_request = bool(attempt_payload.get('stream', False))
    if not is_streaming_request:
        attempt_payload.pop('stream_options', None)

    payload_json = JSONCodec.dumps(attempt_payload)

    r = None
    streaming = False
    try:
        # Upstream v0.13.5: a Tether candidate talks through the relay client,
        # which owns the device connection; every other candidate uses the
        # shared session pool, which is never closed per request.
        session = relay or await get_session()
        r = await session.request(
            method='POST',
            url=request_url,
            data=payload_json,
            headers=headers,
            cookies=cookies,
            ssl=AIOHTTP_CLIENT_SESSION_SSL,
            timeout=get_client_timeout(stream=is_streaming_request),
        )

        if 'text/event-stream' in r.headers.get('Content-Type', ''):
            # SSE with error status: read body and treat as non-stream response.
            if r.status >= 400:
                retry_headers = {k: v for k, v in r.headers.items() if k.lower() in ('retry-after', 'retry-after-ms')}
                error_body = await _decode_provider_body(r)
                if error_body is None:
                    error_body = ''
                error_text = error_body if isinstance(error_body, str) else JSONCodec.dumps(error_body)
                log.warning(
                    'Provider %s returned HTTP %d with SSE content-type: %s',
                    url,
                    r.status,
                    error_text[:1000],
                )
                if is_retryable_error(r.status, None):
                    raise RetryableProviderError(
                        status_code=r.status,
                        detail=_provider_error_detail(error_body),
                        retry_after=parse_retry_after(r.headers.get('Retry-After')),
                        provider_url=url,
                    )
                if isinstance(error_body, (dict, list)):
                    error_json = error_body
                else:
                    try:
                        error_json = JSONCodec.loads(error_body)
                    except JSONCodec.JSONDecodeError:
                        await publish_model_provider_request_failed(
                            request,
                            actor=user,
                            provider='openai-compatible',
                            base_url=url,
                            api_key=key,
                            status=r.status,
                            requested_model=requested_model,
                            upstream_error=error_body,
                        )
                        return JSONResponse(
                            status_code=r.status,
                            content={'error': {'message': error_body, 'code': r.status}},
                            headers=retry_headers,
                        )
                await publish_model_provider_request_failed(
                    request,
                    actor=user,
                    provider='openai-compatible',
                    base_url=url,
                    api_key=key,
                    status=r.status,
                    requested_model=requested_model,
                    upstream_error=error_json,
                )
                return JSONResponse(status_code=r.status, content=error_json, headers=retry_headers)

            # Upstream v0.13.5: a Tether relay streams straight through. The
            # relay response has no aiohttp read window to pre-read, so the
            # failover buffer window below does not apply to it.
            if relay is not None:
                streaming = True
                return StreamingResponse(
                    stream_wrapper(r, relay),
                    status_code=r.status,
                    headers=_clean_proxy_headers(r.headers),
                )

            # Phase 2: buffer window. Pre-read up to 2KB / 500ms so a provider
            # that 200s-then-dies becomes a retryable failure.
            try:
                prefetched = await prefetch_stream_bytes(r, buffer_bytes=2048, timeout_ms=500)
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as prefetch_exc:
                log.warning('Stream prefetch failed for %s: %s', url, prefetch_exc)
                raise RetryableProviderError(
                    status_code=None,
                    detail=f'Stream error during buffer window: {prefetch_exc}',
                    provider_url=url,
                ) from prefetch_exc

            # Past the window — commit to streaming.
            streaming = True
            provider_event = (
                'data: '
                + JSONCodec.dumps(
                    {
                        'provider_selected': {
                            'url': candidate.url,
                            'model_name': candidate.model_name,
                            'position': candidate.position,
                        }
                    }
                )
                + '\n\n'
            ).encode()

            # Adopt upstream's helper which also strips Content-Encoding /
            # Transfer-Encoding so desktop clients don't try to re-decode the
            # already-decoded body. (Issue: aio-libs/aiohttp#4462.)
            response_headers = _clean_proxy_headers(r.headers)
            response_headers['X-Selected-Provider-URL'] = url
            response_headers['X-Selected-Provider-Position'] = str(candidate.position)

            async def _tracked_stream():
                # Release the in-flight slot when the body actually finishes
                # (drained, errored, or client-disconnected) — NOT when the
                # StreamingResponse object is returned below. This is what
                # makes max_concurrent reflect true concurrency.
                try:
                    async for chunk in prefetched_stream_wrapper(
                        r,
                        prefetched_chunks=prefetched,
                        content_handler=stream_chunks_handler,
                        leading_events=[provider_event],
                    ):
                        yield chunk
                finally:
                    await _release_inflight_once()

            return StreamingResponse(
                _tracked_stream(),
                status_code=r.status,
                headers=response_headers,
            )

        # Non-SSE response. The body decides what it is, not the Content-Type:
        # some providers answer a JSON payload with a blank or text/plain
        # Content-Type, which aiohttp's ``json()`` refuses to decode.
        response = await _decode_provider_body(r)

        if r.status >= 400:
            if is_retryable_error(r.status, None):
                raise RetryableProviderError(
                    status_code=r.status,
                    detail=_provider_error_detail(response),
                    retry_after=parse_retry_after(r.headers.get('Retry-After')),
                    provider_url=url,
                )
            # Non-retryable failure: surface it to the provider-failure event
            # stream (mirrors the SSE error branch) before returning to client.
            await publish_model_provider_request_failed(
                request,
                actor=user,
                provider='openai-compatible',
                base_url=url,
                api_key=key,
                status=r.status,
                requested_model=requested_model,
                upstream_error=response,
            )
            if isinstance(response, (dict, list)):
                return JSONResponse(status_code=r.status, content=response)
            return PlainTextResponse(status_code=r.status, content=response)

        if is_responses and isinstance(response, dict):
            response = convert_responses_result(response)

        # Tag the response so downstream persistence can record which provider answered.
        if isinstance(response, dict):
            response.setdefault(
                '_owui_provider',
                {
                    'url': candidate.url,
                    'model_name': candidate.model_name,
                    'position': candidate.position,
                },
            )

        return response

    except RetryableProviderError:
        raise
    except HTTPException:
        raise
    except Exception as e:
        log.exception('Provider %s raised: %s', url, e)
        if is_retryable_error(None, e):
            raise RetryableProviderError(
                status_code=r.status if r else None,
                detail=str(e)[:500],
                provider_url=url,
            ) from e
        raise HTTPException(
            status_code=r.status if r else 500,
            detail=ERROR_MESSAGES.SERVER_CONNECTION_ERROR,
        )
    finally:
        # Non-streaming paths (dict/JSON/PlainText/error returns and raises)
        # release the in-flight slot here. Streaming releases in
        # _tracked_stream's finally when the body actually drains — the
        # once-guard makes a double release harmless if both somehow fire.
        if not streaming:
            await _release_inflight_once()
            # Upstream v0.13.5: the Tether relay is closed with the response.
            # The shared pool session never is.
            await cleanup_response(r, relay)


def _record_api_token_usage(
    request: Request,
    *,
    user,
    result_or_data,
    endpoint: str,
    duration_ms: int,
    usage_override: Optional[dict] = None,
    prompt_estimate: int = 0,
) -> None:
    """Fire-and-forget API token-usage recorder.

    Called from each OpenAI-compatible handler after a successful upstream
    response. Pulls prompt/completion tokens from the response's ``usage``
    block and persists one row to ``api_token_usage``. The api_key_id is
    taken from ``request.state.api_key`` (set by the auth dependency when
    the call was authenticated by an API key) so the analytics view can
    attribute per-key usage.

    Errors here are deliberately swallowed — recording is bookkeeping
    and must never fail the user-facing request.
    """
    try:
        from open_webui.models.api_token_usage import ApiTokenUsages
        from open_webui.utils.token_recorder import extract_response_tokens, resolve_service_key_id

        # `result_or_data` is the dict response (or a dict-like wrapper
        # from the Responses API). We pull usage defensively. The
        # streaming wrapper passes `usage_override` directly (it parsed
        # the SSE chunks itself).
        usage_obj: Any = usage_override
        if usage_obj is None:
            if isinstance(result_or_data, dict):
                usage_obj = result_or_data.get('usage')
            elif hasattr(result_or_data, 'model_dump'):
                try:
                    usage_obj = result_or_data.model_dump().get('usage')
                except Exception:
                    usage_obj = None
        prompt, completion = extract_response_tokens(usage_obj)
        if not prompt and not completion:
            # Upstream didn't report usage (e.g. older models, or a
            # stream that never emitted a usage chunk). Fall back to the
            # pre-flight tiktoken estimate so the row and the cap
            # counters still reflect the request (review W8) rather
            # than silently dropping it.
            if not prompt_estimate:
                return
            prompt = prompt_estimate

        api_key_row = getattr(request.state, 'api_key', None)
        # Group-bound service keys: attribute the row to the key (the
        # synthetic identity id carries "service_key:<row id>").
        service_key_id = resolve_service_key_id(user) or getattr(request.state, 'service_api_key_id', None)
        model_id = (
            (isinstance(result_or_data, dict) and result_or_data.get('model'))
            or (hasattr(result_or_data, 'model') and getattr(result_or_data, 'model', None))
            or 'unknown'
        )
        import asyncio as _asyncio

        _asyncio.create_task(
            ApiTokenUsages.record(
                user_id=user.id,
                api_key_id=api_key_row.id if api_key_row else None,
                service_key_id=service_key_id,
                model_id=model_id,
                endpoint=endpoint,
                prompt_tokens=prompt,
                completion_tokens=completion,
                duration_ms=duration_ms,
                status_code=200,
                trace_id=getattr(request.state, 'trace_id', None),
            )
        )
    except Exception as _exc:
        log.debug('api_token_usage record skipped: %s', _exc)


async def _track_stream_usage_and_caps(
    body,
    *,
    request: Request,
    user,
    model_id: str,
    endpoint: str,
    started: float,
    prompt_estimate: int,
    cap_targets: list,
):
    """Wrap a streaming response body so API token usage is recorded and
    cap counters incremented when the stream actually drains (or errors /
    client-disconnects) — NOT when the StreamingResponse object is returned
    (review finding B5: the previous code recorded nothing for streams).

    Scans SSE ``data:`` lines for a usage block (the final chunk carries
    one when ``stream_options.include_usage`` was set, which
    process_chat_payload already requests for usage-capable models).
    Falls back to the pre-flight tiktoken estimate when the upstream
    never reports one (review W8).
    """
    from open_webui.utils.json_codec import JSONCodec
    from open_webui.utils.token_caps import TokenCaps as _Tracker
    from open_webui.utils.token_recorder import extract_response_tokens

    last_usage: Optional[dict] = None
    try:
        async for chunk in body:
            try:
                text = chunk.decode('utf-8', errors='ignore') if isinstance(chunk, (bytes, bytearray)) else str(chunk)
                for line in text.splitlines():
                    line = line.strip()
                    if not line.startswith('data:'):
                        continue
                    data_str = line[5:].strip()
                    if not data_str or data_str == '[DONE]':
                        continue
                    try:
                        obj = JSONCodec.loads(data_str)
                    except Exception:
                        continue
                    if isinstance(obj, dict) and obj.get('usage'):
                        last_usage = obj['usage']
            except Exception:
                pass
            yield chunk
    finally:
        try:
            prompt, completion = extract_response_tokens(last_usage)
            if not prompt and not completion:
                prompt = prompt_estimate
            _record_api_token_usage(
                request,
                user=user,
                result_or_data={'model': model_id},
                endpoint=endpoint,
                duration_ms=int((time.monotonic() - started) * 1000),
                usage_override={'prompt_tokens': prompt, 'completion_tokens': completion},
                prompt_estimate=prompt_estimate,
            )
            total = prompt + completion
            if total > 0 and cap_targets:
                await _Tracker.record(request.app.state, cap_targets, total)
        except Exception as _exc:
            log.debug('stream usage/cap tracking skipped: %s', _exc)


async def _enforce_token_caps(
    request: Request,
    user,
    model_id: Optional[str],
    projected_tokens: int,
) -> list[tuple[str, str]]:
    """Shared token-cap pre-flight for the OpenAI-compatible handlers
    (chat / embeddings / responses).

    Loads the configured caps from the ``token_caps`` DB config, collects
    the applicable targets (user + the user's groups + the model + the
    API key when the call was key-authenticated), and raises
    ``HTTPException(429)`` with a structured body when
    ``projected_tokens`` would exceed any cap. Returns the targets list
    for the caller's post-flight increment (empty when no caps are
    configured — the common case, so the whole function is a no-op then).

    The api_key target is appended IN ADDITION to the owning user's
    target (spec: "api_key cap summed with the owner's user cap" —
    independent counters, both apply to a key-authenticated call).
    """
    from open_webui.utils.token_caps import TokenCap as _TokenCapDataclass
    from open_webui.utils.token_caps import TokenCaps as _Tracker

    targets: list[tuple[str, str]] = []
    caps_map: dict[tuple[str, str], _TokenCapDataclass] = {}
    try:
        storage = (await Config.get('token_caps')) or []
        if isinstance(storage, list):
            for entry in storage:
                if not isinstance(entry, dict):
                    continue
                ttype = entry.get('target_type')
                tid = entry.get('target_id')
                if not ttype or not tid:
                    continue
                caps_map[(ttype, tid)] = _TokenCapDataclass(
                    target_type=ttype,
                    target_id=tid,
                    hourly=int(entry.get('hourly') or 0),
                    daily=int(entry.get('daily') or 0),
                    weekly=int(entry.get('weekly') or 0),
                    monthly=int(entry.get('monthly') or 0),
                )
    except Exception:
        pass

    # Service-key-authenticated requests: caps are GROUP-bound by design —
    # collect_applicable_targets returns ONLY the bound group's target (no
    # user target: there is no owning user; no model / api_key target).
    service_key_row = getattr(request.state, 'service_api_key', None)
    if service_key_row is not None:
        targets.extend(
            _Tracker.collect_applicable_targets(
                user_id=None,
                group_ids=[],
                model_id=None,
                service_key_group_ids=[service_key_row.group_id],
            )
        )
    else:
        # `user.groups` on the ORM model always validates to [] — query the
        # membership table instead (same as builtin.py's grep_knowledge_files).
        group_ids: list[str] = []
        try:
            from open_webui.models.groups import Groups

            user_groups = await Groups.get_groups_by_member_id(user.id)
            group_ids = [g.id for g in user_groups or []]
        except Exception:
            group_ids = []

        api_key_row = getattr(request.state, 'api_key', None)
        targets.extend(
            _Tracker.collect_applicable_targets(
                user_id=user.id,
                group_ids=group_ids,
                model_id=model_id,
                api_key_user_id=(api_key_row.user_id if api_key_row else None),
            )
        )
        if api_key_row is not None:
            targets.append(('api_key', api_key_row.id))

    if caps_map and targets:
        hit = await _Tracker.check(request.app.state, caps_map, targets, projected_tokens)
        if hit is not None:
            raise HTTPException(
                status_code=429,
                detail={
                    'error': 'Token cap exceeded',
                    'cap': f'{hit.cap.target_type}:{hit.cap.target_id}',
                    'window': hit.window,
                    'limit': hit.limit,
                    'current': hit.current,
                    'would_be': hit.would_be,
                },
            )
    return targets


def _record_provider_failure(request: Request, error: RetryableProviderError) -> None:
    """Mark a provider as unhealthy in the app-state cache.

    The ban is bounded to a static 15-second cool-off: a single
    failure takes the provider out for 15s, the next chat after that
    retries it; if it fails again the cooldown simply resets to 15s
    again. We deliberately cap any upstream ``Retry-After`` to 15s so
    the value cannot accumulate (a long ``Retry-After`` would otherwise
    hold the primary out of the rotation for minutes).
    """
    if not error.provider_url:
        return
    health = getattr(request.app.state, 'PROVIDER_HEALTH', None)
    if health is None:
        request.app.state.PROVIDER_HEALTH = {}
        health = request.app.state.PROVIDER_HEALTH
    unhealthy_for = min(15.0, float(error.retry_after)) if error.retry_after is not None else 15
    entry = health.setdefault(error.provider_url, {})
    entry['status'] = 'unhealthy'
    entry['last_error'] = error.detail
    entry['last_error_at'] = time.time()
    entry['last_error_status'] = error.status_code
    entry['unhealthy_until'] = time.time() + unhealthy_for

    # Force a fresh health probe in the background so the next request
    # sees a current status instead of waiting up to 30s for the
    # periodic loop to re-check. The probe itself respects the
    # ``unhealthy_until`` stamp we just wrote (a healthy response won't
    # unban a provider mid-cooldown) so this is purely a faster re-check
    # when the cooldown has already expired.
    try:
        import asyncio as _asyncio

        from open_webui.utils.provider_health import _run_health_checks

        _asyncio.create_task(_run_health_checks(request.app))
    except Exception:
        # Probe scheduling is best-effort; the periodic loop is the
        # fallback. Never let a transient scheduling failure escape.
        pass


async def embeddings(request: Request, form_data: dict, user):
    """
    Calls the embeddings endpoint for OpenAI-compatible providers.

    Args:
        request (Request): The FastAPI request context.
        form_data (dict): OpenAI-compatible embeddings payload.
        user (UserModel): The authenticated user.

    Returns:
        dict: OpenAI-compatible embeddings response.
    """
    _req_started = time.monotonic()

    # Token-cap pre-flight (same shared helper as the chat path). The
    # projected count is the tiktoken estimate of the embeddings input
    # (string or list of strings).
    from open_webui.utils.token_recorder import count_text_tokens

    _prompt_estimate = count_text_tokens(form_data.get('input'), form_data.get('model'))
    _token_cap_targets = await _enforce_token_caps(request, user, form_data.get('model'), _prompt_estimate)

    idx = 0
    # Find correct backend url/key based on model
    model_id = form_data.get('model')
    # Check if model is already in app state cache to avoid expensive get_all_models() call
    models = request.app.state.OPENAI_MODELS
    if not models or model_id not in models:
        await get_all_models(request, user=user)
        models = request.app.state.OPENAI_MODELS
    if model_id in models:
        idx = models[model_id]['urlIdx']

    url, key, api_config = await get_openai_connection(idx)

    form_data['model'] = strip_provider_model_prefix(form_data['model'], api_config.get('prefix_id'))
    # Prepare payload/body
    body = JSONCodec.dumps(form_data)

    r = None
    streaming = False

    headers, cookies = await get_headers_and_cookies(request, url, key, api_config, user=user)

    if api_config.get('azure') or api_config.get('provider') == 'azure':
        # Only set api-key header if not using Azure Entra ID authentication
        auth_type = api_config.get('auth_type', 'bearer')
        if auth_type not in ('azure_ad', 'microsoft_entra_id'):
            headers['api-key'] = key

        # Azure v1 format: base URL already ends with /openai/v1,
        # model stays in the payload, no deployment URL rewriting.
        is_azure_v1 = bool(re.search(r'/openai/v1(?:/|$)', url))

        if is_azure_v1:
            embeddings_url = f'{url.rstrip("/")}/embeddings'
        else:
            api_version = api_config.get('api_version', '2023-03-15-preview')
            model = _sanitize_model_for_url(form_data.get('model', ''))
            embeddings_url = f'{url}/openai/deployments/{model}/embeddings?api-version={api_version}'
            headers['api-version'] = api_version
    else:
        embeddings_url = f'{url}/embeddings'
    requested_model = form_data.get('model')

    try:
        session = await get_session()
        r = await session.request(
            method='POST',
            url=embeddings_url,
            data=body,
            headers=headers,
            cookies=cookies,
            timeout=get_client_timeout(),
            ssl=AIOHTTP_CLIENT_SESSION_SSL,
        )

        if 'text/event-stream' in r.headers.get('Content-Type', ''):
            streaming = True
            return StreamingResponse(
                # Wrap so usage is recorded + caps incremented when the
                # stream drains (same pattern as the chat path).
                _track_stream_usage_and_caps(
                    stream_wrapper(r, passthrough=True),
                    request=request,
                    user=user,
                    model_id=(form_data.get('model') or 'unknown'),
                    endpoint='embedding',
                    started=_req_started,
                    prompt_estimate=_prompt_estimate,
                    cap_targets=_token_cap_targets,
                ),
                status_code=r.status,
                headers=_clean_proxy_headers(r.headers),
            )
        else:
            try:
                response_data = await r.json(loads=JSONCodec.loads)
            except Exception:
                response_data = await r.text()

            if r.status >= 400:
                retry_headers = {k: v for k, v in r.headers.items() if k.lower() in ('retry-after', 'retry-after-ms')}
                await publish_model_provider_request_failed(
                    request,
                    actor=user,
                    provider='openai-compatible',
                    base_url=url,
                    api_key=key,
                    status=r.status,
                    requested_model=requested_model,
                    upstream_error=response_data,
                )
                if isinstance(response_data, (dict, list)):
                    return JSONResponse(status_code=r.status, content=response_data, headers=retry_headers)
                else:
                    return PlainTextResponse(status_code=r.status, content=response_data, headers=retry_headers)

            # Record usage + tick cap counters for the successful call.
            _record_api_token_usage(
                request,
                user=user,
                result_or_data=response_data,
                endpoint='embedding',
                duration_ms=int((time.monotonic() - _req_started) * 1000),
                prompt_estimate=_prompt_estimate,
            )
            try:
                _usage = response_data.get('usage') if isinstance(response_data, dict) else None
                _post_total = (
                    int((_usage or {}).get('total_tokens') or 0)
                    or (
                        int((_usage or {}).get('prompt_tokens') or 0)
                        + int((_usage or {}).get('completion_tokens') or 0)
                    )
                    or _prompt_estimate
                )
                if _post_total > 0 and _token_cap_targets:
                    from open_webui.utils.token_caps import TokenCaps as _TrackerSingleton

                    await _TrackerSingleton.record(request.app.state, _token_cap_targets, _post_total)
            except Exception as _cap_exc:
                log.debug('embedding cap post-flight skipped: %s', _cap_exc)
            return response_data
    except Exception as e:
        log.exception(e)
        raise HTTPException(
            status_code=r.status if r else 500,
            detail=ERROR_MESSAGES.SERVER_CONNECTION_ERROR,
        )
    finally:
        if not streaming:
            await cleanup_response(r)


class ResponsesForm(BaseModel):
    model_config = ConfigDict(extra='allow')

    model: str
    input: list | str | None = None
    instructions: str | None = None
    stream: bool | None = None
    temperature: float | None = None
    max_output_tokens: int | None = None
    top_p: float | None = None
    tools: list | None = None
    tool_choice: str | dict | None = None
    text: dict | None = None
    truncation: str | None = None
    metadata: dict | None = None
    store: bool | None = None
    reasoning: dict | None = None
    previous_response_id: str | None = None


@router.post('/responses')
async def responses(
    request: Request,
    form_data: ResponsesForm,
    user=Depends(get_verified_user),
):
    """
    Forward requests to the OpenAI Responses API endpoint.
    Routes to the correct upstream backend based on the model field.
    """
    _req_started = time.monotonic()

    # Token-cap pre-flight (same shared helper as the chat / embeddings
    # paths). The Responses API input is a string or a list of content
    # items — count_text_tokens handles both shapes.
    from open_webui.utils.token_recorder import count_text_tokens

    _prompt_estimate = count_text_tokens(form_data.input, form_data.model)
    _token_cap_targets = await _enforce_token_caps(request, user, form_data.model, _prompt_estimate)

    payload = form_data.model_dump(exclude_none=True)
    is_streaming_request = bool(payload.get('stream', False))

    idx = 0
    model_id = form_data.model
    set_audit_model(model_id)

    # Enforce per-model access control
    await check_model_access(user, await Models.get_model_by_id(model_id), BYPASS_MODEL_ACCESS_CONTROL)

    if model_id:
        models = request.app.state.OPENAI_MODELS
        if not models or model_id not in models:
            await get_all_models(request, user=user)
            models = request.app.state.OPENAI_MODELS
        if model_id in models:
            idx = models[model_id]['urlIdx']

    url, key, api_config = await get_openai_connection(idx)

    payload['model'] = strip_provider_model_prefix(payload['model'], api_config.get('prefix_id'))
    body = JSONCodec.dumps(payload)

    r = None
    streaming = False

    try:
        headers, cookies = await get_headers_and_cookies(request, url, key, api_config, user=user)

        if api_config.get('azure') or api_config.get('provider') == 'azure':
            auth_type = api_config.get('auth_type', 'bearer')
            if auth_type not in ('azure_ad', 'microsoft_entra_id'):
                headers['api-key'] = key

            is_azure_v1 = bool(re.search(r'/openai/v1(?:/|$)', url))

            if is_azure_v1:
                request_url = f'{url.rstrip("/")}/responses'
            else:
                api_version = api_config.get('api_version', '2023-03-15-preview')
                headers['api-version'] = api_version
                model = _sanitize_model_for_url(payload.get('model', ''))
                request_url = f'{url}/openai/deployments/{model}/responses?api-version={api_version}'
        else:
            request_url = f'{url}/responses'

        session = await get_session()
        r = await session.request(
            method='POST',
            url=request_url,
            data=body,
            headers=headers,
            cookies=cookies,
            ssl=AIOHTTP_CLIENT_SESSION_SSL,
            timeout=get_client_timeout(stream=is_streaming_request),
        )

        # Check if response is SSE
        if 'text/event-stream' in r.headers.get('Content-Type', ''):
            streaming = True
            return StreamingResponse(
                # Wrap so usage is recorded + caps incremented when the
                # stream drains (same pattern as the chat / embeddings paths).
                _track_stream_usage_and_caps(
                    stream_wrapper(r, passthrough=True),
                    request=request,
                    user=user,
                    model_id=(payload.get('model') or 'unknown'),
                    endpoint='response',
                    started=_req_started,
                    prompt_estimate=_prompt_estimate,
                    cap_targets=_token_cap_targets,
                ),
                status_code=r.status,
                headers=_clean_proxy_headers(r.headers),
            )
        else:
            try:
                response_data = await r.json(loads=JSONCodec.loads)
            except Exception:
                response_data = await r.text()

            if r.status >= 400:
                retry_headers = {k: v for k, v in r.headers.items() if k.lower() in ('retry-after', 'retry-after-ms')}
                await publish_model_provider_request_failed(
                    request,
                    actor=user,
                    provider='openai-compatible',
                    base_url=url,
                    api_key=key,
                    status=r.status,
                    requested_model=payload.get('model'),
                    upstream_error=response_data,
                )
                if isinstance(response_data, (dict, list)):
                    return JSONResponse(status_code=r.status, content=response_data, headers=retry_headers)
                else:
                    return PlainTextResponse(status_code=r.status, content=response_data, headers=retry_headers)

            # Record usage + tick cap counters for the successful call.
            _record_api_token_usage(
                request,
                user=user,
                result_or_data=response_data,
                endpoint='response',
                duration_ms=int((time.monotonic() - _req_started) * 1000),
                prompt_estimate=_prompt_estimate,
            )
            try:
                _usage = response_data.get('usage') if isinstance(response_data, dict) else None
                _post_total = (
                    int((_usage or {}).get('total_tokens') or 0)
                    or (
                        int((_usage or {}).get('prompt_tokens') or 0)
                        + int((_usage or {}).get('completion_tokens') or 0)
                        or int((_usage or {}).get('input_tokens') or 0) + int((_usage or {}).get('output_tokens') or 0)
                    )
                    or _prompt_estimate
                )
                if _post_total > 0 and _token_cap_targets:
                    from open_webui.utils.token_caps import TokenCaps as _TrackerSingleton

                    await _TrackerSingleton.record(request.app.state, _token_cap_targets, _post_total)
            except Exception as _cap_exc:
                log.debug('response cap post-flight skipped: %s', _cap_exc)
            return response_data

    except HTTPException:
        raise
    except Exception as e:
        log.exception(e)
        raise HTTPException(
            status_code=r.status if r else 500,
            detail=ERROR_MESSAGES.SERVER_CONNECTION_ERROR,
        )
    finally:
        if not streaming:
            await cleanup_response(r)


@router.api_route('/{path:path}', methods=['GET', 'POST', 'PUT', 'DELETE'])
async def proxy(path: str, request: Request, user=Depends(get_verified_user)):
    """
    Deprecated: proxy all requests to OpenAI API.
    Disabled by default. Set ENABLE_OPENAI_API_PASSTHROUGH=True to enable.
    """

    if not ENABLE_OPENAI_API_PASSTHROUGH:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='Direct API passthrough is disabled. Set ENABLE_OPENAI_API_PASSTHROUGH=True to enable.',
        )

    body = await request.body()

    # Parse JSON body to resolve model-based routing
    payload = None
    if body:
        try:
            payload = JSONCodec.loads(body)
        except (JSONCodec.JSONDecodeError, ValueError):
            payload = None
    is_streaming_request = bool(payload.get('stream', False)) if isinstance(payload, dict) else False

    idx = 0
    model_id = payload.get('model') if isinstance(payload, dict) else None
    set_audit_model(model_id)
    if model_id:
        models = request.app.state.OPENAI_MODELS
        if not models or model_id not in models:
            await get_all_models(request, user=user)
            models = request.app.state.OPENAI_MODELS
        if model_id in models:
            idx = models[model_id]['urlIdx']

    url, key, api_config = await get_openai_connection(idx)
    base_url = url

    r = None
    streaming = False

    try:
        headers, cookies = await get_headers_and_cookies(request, url, key, api_config, user=user)

        if api_config.get('azure') or api_config.get('provider') == 'azure':
            # Only set api-key header if not using Azure Entra ID authentication
            auth_type = api_config.get('auth_type', 'bearer')
            if auth_type not in ('azure_ad', 'microsoft_entra_id'):
                headers['api-key'] = key

            is_azure_v1 = bool(re.search(r'/openai/v1(?:/|$)', url))

            if is_azure_v1:
                qs = request.url.query
                request_url = f'{url.rstrip("/")}/{path}' + (f'?{qs}' if qs else '')
            else:
                api_version = api_config.get('api_version', '2023-03-15-preview')
                headers['api-version'] = api_version

                payload = JSONCodec.loads(body)
                url, payload = convert_to_azure_payload(url, payload, api_version)
                body = JSONCodec.dumps(payload).encode()

                request_url = f'{url}/{path}?api-version={api_version}'
        else:
            request_url = f'{url}/{path}'

        session = await get_session()
        r = await session.request(
            method=request.method,
            url=request_url,
            data=body,
            headers=headers,
            cookies=cookies,
            ssl=AIOHTTP_CLIENT_SESSION_SSL,
            timeout=get_client_timeout(stream=is_streaming_request),
        )

        # Check if response is SSE
        if 'text/event-stream' in r.headers.get('Content-Type', ''):
            streaming = True
            return StreamingResponse(
                stream_wrapper(r, passthrough=True),
                status_code=r.status,
                headers=_clean_proxy_headers(r.headers),
            )
        else:
            try:
                response_data = await r.json(loads=JSONCodec.loads)
            except Exception:
                response_data = await r.text()

            if r.status >= 400:
                retry_headers = {k: v for k, v in r.headers.items() if k.lower() in ('retry-after', 'retry-after-ms')}
                await publish_model_provider_request_failed(
                    request,
                    actor=user,
                    provider='openai-compatible',
                    base_url=base_url,
                    api_key=key,
                    status=r.status,
                    requested_model=model_id,
                    upstream_error=response_data,
                )
                if isinstance(response_data, (dict, list)):
                    return JSONResponse(status_code=r.status, content=response_data, headers=retry_headers)
                else:
                    return PlainTextResponse(status_code=r.status, content=response_data, headers=retry_headers)

            return response_data

    except HTTPException:
        raise
    except Exception as e:
        log.exception(e)
        # LICENSE covers this Open WebUI error identifier.
        # Do not alter, remove, obscure, or replace it except as LICENSE permits:
        # https://docs.openwebui.com/license.
        raise HTTPException(
            status_code=r.status if r else 500,
            detail='Open WebUI: Server Connection Error',
        )
    finally:
        if not streaming:
            await cleanup_response(r)
