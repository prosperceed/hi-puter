"""Local language model client.

Talks to an Ollama server (https://ollama.com) over its HTTP API using only the standard
library. Ollama runs the model on this machine and supports native tool calling.
"""

import json
import logging
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Any, Protocol

from hi_puter.core.errors import ModelError, ModelTimeout

log = logging.getLogger("hi_puter")

Message = dict[str, Any]
LOAD_TIMEOUT_SECONDS = 300.0
PULL_IDLE_TIMEOUT = 120.0


@dataclass(frozen=True)
class ToolCall:
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class ChatReply:
    content: str
    tool_calls: list[ToolCall] = field(default_factory=list)

    def as_message(self) -> Message:
        """The assistant turn to append to the conversation before sending tool results."""
        message: Message = {"role": "assistant", "content": self.content}
        if self.tool_calls:
            message["tool_calls"] = [
                {"function": {"name": call.name, "arguments": call.arguments}}
                for call in self.tool_calls
            ]
        return message


class ChatModel(Protocol):
    def chat(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]],
        timeout: float | None = None,
        max_tokens: int | None = None,
    ) -> ChatReply: ...


class OllamaClient:
    def __init__(
        self,
        host: str,
        model: str,
        *,
        temperature: float = 0.2,
        context_tokens: int = 4096,
        timeout: float = 90.0,
        keep_alive: str = "24h",
        reply_tokens: int = 160,
    ) -> None:
        self.host = host.rstrip("/")
        self.model = model
        self.temperature = temperature
        self.context_tokens = context_tokens
        self.timeout = timeout
        self.keep_alive = keep_alive
        # Spoken replies are a sentence or two; on a slow CPU every extra token costs ~0.5 s.
        self.reply_tokens = reply_tokens
        # Thinking makes small models far slower on CPU and adds nothing to short spoken replies.
        self._send_think = True

    def chat(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]],
        timeout: float | None = None,
        max_tokens: int | None = None,
    ) -> ChatReply:
        body = self._chat_body(messages, tools)
        if max_tokens is not None:
            # Only the reply length changes, which does not make Ollama reload the model.
            body["options"]["num_predict"] = max_tokens
        try:
            data = self._post("/api/chat", body, timeout=timeout)
        except ModelError as exc:
            # Older servers and non-thinking models reject the "think" field: retry without it.
            if self._send_think and "think" in str(exc).lower():
                self._send_think = False
                return self.chat(messages, tools, timeout, max_tokens)
            raise
        return parse_reply(data)

    def version(self) -> str | None:
        try:
            return str(self._get("/api/version").get("version", "unknown"))
        except ModelError:
            return None

    def models(self, timeout: float | None = None) -> list[str]:
        """Names of the models Ollama has downloaded."""
        models = self._get("/api/tags", timeout).get("models", [])
        return sorted(str(item.get("name", "")) for item in models if isinstance(item, dict))

    def has_model(self) -> bool:
        names = set(self.models())
        wanted = self.model if ":" in self.model else f"{self.model}:latest"
        return wanted in names or self.model in names

    def warm(self) -> None:
        """Load the model into memory. Reading it from disk can take minutes on a slow laptop.

        The options must match `chat`, or Ollama reloads the model on the first real request.
        """
        body = {
            "model": self.model,
            "keep_alive": self.keep_alive,
            "stream": False,
            "options": self._options(),
        }
        self._post("/api/generate", body, timeout=max(self.timeout, LOAD_TIMEOUT_SECONDS))

    def pull(self, on_progress: Callable[[str, int, int], None] | None = None) -> None:
        """Download the model through Ollama, reporting (status, bytes done, bytes total)."""
        request = urllib.request.Request(  # noqa: S310 (scheme checked below)
            f"{self.host}/api/pull",
            data=json.dumps({"model": self.model, "stream": True}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        if not request.full_url.startswith(("http://", "https://")):
            raise ModelError(f"Refusing to contact {request.full_url}")
        try:
            # The timeout applies to each read, so a slow but steady download never trips it.
            with urllib.request.urlopen(request, timeout=PULL_IDLE_TIMEOUT) as response:  # noqa: S310
                for raw in response:
                    if not raw.strip():
                        continue
                    event = json.loads(raw)
                    if "error" in event:
                        raise ModelError(f"Ollama couldn't download {self.model}: {event['error']}")
                    if on_progress is not None:
                        on_progress(
                            str(event.get("status", "")),
                            int(event.get("completed") or 0),
                            int(event.get("total") or 0),
                        )
        except urllib.error.HTTPError as exc:
            raise ModelError(f"Ollama error {exc.code}: {_error_detail(exc)}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ModelError(f"Download of {self.model} stopped: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise ModelError("Ollama returned an unreadable response.") from exc

    def unload(self) -> None:
        """Free the model's memory now instead of when keep_alive runs out."""
        self._post("/api/generate", {"model": self.model, "keep_alive": 0}, timeout=15)

    def _options(self) -> dict[str, Any]:
        return {"temperature": self.temperature, "num_ctx": self.context_tokens}

    def _chat_body(self, messages: list[Message], tools: list[dict[str, Any]]) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "keep_alive": self.keep_alive,
            "options": {**self._options(), "num_predict": self.reply_tokens},
        }
        if tools:
            body["tools"] = tools
        if self._send_think:
            # Thinking makes small models far slower on CPU and adds nothing to spoken replies.
            body["think"] = False
        return body

    def _get(self, path: str, timeout: float | None = None) -> dict[str, Any]:
        url = f"{self.host}{path}"
        return self._request(urllib.request.Request(url, method="GET"), timeout)  # noqa: S310

    def _post(
        self, path: str, body: dict[str, Any], timeout: float | None = None
    ) -> dict[str, Any]:
        request = urllib.request.Request(  # noqa: S310 (scheme checked in _request)
            f"{self.host}{path}",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        return self._request(request, timeout)

    def _request(
        self, request: urllib.request.Request, timeout: float | None = None
    ) -> dict[str, Any]:
        if not request.full_url.startswith(("http://", "https://")):
            raise ModelError(f"Refusing to contact {request.full_url}")
        wait = timeout or self.timeout
        try:
            # Scheme checked above; the host is limited to localhost unless llm.allow_remote is set.
            with urllib.request.urlopen(request, timeout=wait) as response:  # noqa: S310
                payload = json.loads(response.read().decode() or "{}")
        except urllib.error.HTTPError as exc:
            detail = _error_detail(exc)
            if exc.code == HTTPStatus.NOT_FOUND and "not found" in detail.lower():
                raise ModelError(
                    f"The model {self.model} is not downloaded. Run: ollama pull {self.model}"
                ) from exc
            raise ModelError(f"Ollama error {exc.code}: {detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, TimeoutError) or "timed out" in str(reason):
                raise ModelTimeout(
                    f"Ollama didn't answer within {wait:.0f}s. The model may still be loading, "
                    "or the computer is short on memory."
                ) from exc
            raise ModelError(f"Cannot reach Ollama at {self.host}. Is it running? ({exc})") from exc
        except json.JSONDecodeError as exc:
            raise ModelError("Ollama returned an unreadable response.") from exc
        if not isinstance(payload, dict):
            raise ModelError("Ollama returned an unexpected response.")
        return payload


def parse_reply(data: dict[str, Any]) -> ChatReply:
    message = data.get("message") or {}
    calls: list[ToolCall] = []
    for raw in message.get("tool_calls") or []:
        function = raw.get("function") or {}
        name = str(function.get("name", "")).strip()
        arguments = function.get("arguments") or {}
        if isinstance(arguments, str):  # some servers send JSON text
            try:
                arguments = json.loads(arguments)
            except json.JSONDecodeError:
                arguments = {}
        if name:
            calls.append(ToolCall(name, arguments if isinstance(arguments, dict) else {}))
    return ChatReply(str(message.get("content") or ""), calls)


def _error_detail(exc: urllib.error.HTTPError) -> str:
    try:
        body = json.loads(exc.read().decode() or "{}")
        return str(body.get("error", exc.reason))
    except (json.JSONDecodeError, OSError, UnicodeDecodeError):
        return str(exc.reason)
