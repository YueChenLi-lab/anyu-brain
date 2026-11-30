"""Provider-neutral completion interface and an opt-in Chat Completions HTTP adapter."""

import asyncio
import json
import math
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Protocol
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .contracts import ContractError, ErrorCode
from .safety import require


@dataclass(frozen=True)
class ModelPrompt:
    instructions: str
    data: str


class ModelProvider(Protocol):
    async def complete(self, prompt: ModelPrompt) -> str: ...


@dataclass(frozen=True)
class ProviderConfig:
    provider: str
    model: str
    api_url: str
    api_key: str = field(repr=False)
    allow_network: bool = False
    timeout_s: float = 5.0

    def __post_init__(self):
        require(self.provider in {"openai", "openai-compatible"}, ErrorCode.INVALID_ARGUMENT,
                "unknown model provider protocol")
        require(bool(self.model.strip()), ErrorCode.INVALID_ARGUMENT, "model name is missing")
        require(bool(self.api_key) and all(33 <= ord(char) <= 126 for char in self.api_key),
                ErrorCode.FORBIDDEN, "model API key is missing or invalid")
        try:
            url = urlsplit(self.api_url)
        except ValueError as error:
            raise ContractError(ErrorCode.INVALID_ARGUMENT, "invalid model API URL") from error
        local_http = url.scheme == "http" and url.hostname in {"127.0.0.1", "::1"}
        require(bool(url.hostname and url.path) and url.username is None and url.password is None
                and not (url.fragment or url.query)
                and (url.scheme == "https" or local_http), ErrorCode.INVALID_ARGUMENT, "invalid model API URL")
        require(math.isfinite(self.timeout_s) and self.timeout_s > 0,
                ErrorCode.INVALID_ARGUMENT, "invalid model API timeout")

    @classmethod
    def from_env(cls, variables: Mapping[str, str] | None = None) -> "ProviderConfig":
        env = os.environ if variables is None else variables
        enabled = env.get("ANYU_LLM_ALLOW_NETWORK", "0") == "1"
        require(enabled, ErrorCode.FORBIDDEN, "model network access is disabled")
        try:
            timeout = float(env.get("ANYU_LLM_TIMEOUT_S", "5"))
        except ValueError as error:
            raise ContractError(ErrorCode.INVALID_ARGUMENT, "invalid model API timeout") from error
        return cls(
            env.get("ANYU_LLM_PROVIDER", "openai-compatible"), env.get("ANYU_LLM_MODEL", ""),
            env.get("ANYU_LLM_API_URL", ""), env.get("ANYU_LLM_API_KEY", ""),
            allow_network=enabled, timeout_s=timeout,
        )


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, file, code, message, headers, new_url):
        return None


class ChatCompletionsProvider:
    _MAX_BYTES = 262144

    def __init__(self, config: ProviderConfig):
        self._config = config

    async def complete(self, prompt: ModelPrompt) -> str:
        require(self._config.allow_network is True, ErrorCode.FORBIDDEN, "model network access is disabled")
        try:
            return await asyncio.wait_for(asyncio.to_thread(self._complete, prompt), self._config.timeout_s)
        except (OSError, asyncio.TimeoutError):
            raise ContractError(ErrorCode.BACKEND_FAILURE, "model API request failed") from None

    def _complete(self, prompt: ModelPrompt) -> str:
        config = self._config
        system_role = "developer" if config.provider == "openai" else "system"
        payload = {
            "model": config.model, "stream": False, "response_format": {"type": "json_object"},
            "messages": [{"role": system_role, "content": prompt.instructions},
                         {"role": "user", "content": prompt.data}],
        }
        request = Request(
            config.api_url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), method="POST",
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {config.api_key}"},
        )
        handlers = [_NoRedirect()]
        if urlsplit(config.api_url).scheme == "http":
            handlers.append(ProxyHandler({}))
        opener = build_opener(*handlers)
        with opener.open(request, timeout=config.timeout_s) as response:
            raw = response.read(self._MAX_BYTES + 1)
        require(len(raw) <= self._MAX_BYTES, ErrorCode.INVALID_PLAN, "model API response was too large")
        try:
            choices = json.loads(raw)["choices"]
            require(type(choices) is list and len(choices) == 1,
                    ErrorCode.INVALID_PLAN, "model API did not supply one completion")
            choice = choices[0]
            message = choice["message"]
            require(choice["finish_reason"] == "stop" and message["role"] == "assistant"
                    and not any(message.get(key) for key in ("tool_calls", "function_call", "refusal")),
                    ErrorCode.INVALID_PLAN, "model API did not return a completed text response")
            content = message["content"]
            require(type(content) is str and bool(content), ErrorCode.INVALID_PLAN, "model response contained no text")
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError) as error:
            if isinstance(error, ContractError):
                raise
            raise ContractError(ErrorCode.INVALID_PLAN, "invalid model API response") from None
        return content
