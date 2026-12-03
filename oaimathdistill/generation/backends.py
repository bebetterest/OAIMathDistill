"""OpenAI-compatible chat requests and response parsing."""

from __future__ import annotations

import http.client
import json
import os
import re
import shlex
from pathlib import Path
import threading
import urllib.error
import urllib.parse
import urllib.request

from .core import check_keys, positive, require_text, save_json


class BackendError(RuntimeError):
    pass


class TransientBackendError(BackendError):
    """A diagnosed temporary transport failure eligible for configured retries."""


class ChatBackend:
    kind = "chat"

    def __init__(self, config: dict):
        check_keys(config, {"kind", "base_url", "model", "timeout", "max_tokens", "token_field", "stream",
                            "temperature", "json_mode", "api_key_env", "env_file", "proxy_mode", "extra"}, "chat backend")
        positive(config.get("timeout", 120), "chat timeout")
        positive(config.get("max_tokens", 8192), "max_tokens", integer=True)
        require_text(config.get("model"), "Chat backend explicit model")
        if "api_key_env" in config:
            require_text(config["api_key_env"], "api_key_env")
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", config["api_key_env"]):
                raise ValueError("api_key_env must be an environment variable name")
        if "env_file" in config:
            require_text(config["env_file"], "env_file")
            if "api_key_env" not in config:
                raise ValueError("env_file requires api_key_env")
        if config.get("token_field", "max_tokens") not in {"max_tokens", "max_completion_tokens"}:
            raise ValueError("token_field must be max_tokens or max_completion_tokens")
        if type(config.get("json_mode", True)) is not bool:
            raise ValueError("json_mode must be a boolean")
        if type(config.get("stream", False)) is not bool:
            raise ValueError("stream must be a boolean")
        if not isinstance(config.get("proxy_mode", "system"), str) or config.get("proxy_mode", "system") not in {"system", "direct"}:
            raise ValueError("proxy_mode must be system or direct")
        if "temperature" in config and (type(config["temperature"]) not in (int, float) or
                                         not 0 <= config["temperature"] < float("inf")):
            raise ValueError("temperature must be a finite nonnegative number")
        extra = config.get("extra", {})
        if not isinstance(extra, dict):
            raise ValueError("Chat extra must be a table/object")
        if set(extra) & {"messages", "model", "stream", "stream_options", "response_format", "max_tokens", "max_completion_tokens", "proxy_mode"}:
            raise ValueError("Chat extra cannot override routing, format, or token fields")
        self.config = config
        base = require_text(config.get("base_url"), "Chat base_url").rstrip("/")
        parsed = urllib.parse.urlsplit(base)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or
            parsed.query or parsed.fragment or any(char.isspace() for char in base)):
            raise ValueError("Chat base_url must be an HTTP(S) URL without credentials, query, fragment, or whitespace")
        # Accessing port validates malformed/non-numeric and out-of-range values.
        parsed.port
        self.url = base if base.endswith("/chat/completions") else base + "/chat/completions"
        self._closed = threading.Event()

    def close(self) -> None:
        self._closed.set()

    @staticmethod
    def _credential_value(value: str, name: str) -> str:
        # urllib header errors may echo malformed values, so reject them first.
        if not value or any(not 33 <= ord(char) <= 126 for char in value):
            raise BackendError(f"Invalid credential characters for {name}")
        return value

    def credential(self, cwd: Path) -> str:
        name = self.config.get("api_key_env")
        if not name:
            return ""
        if os.environ.get(name):
            return self._credential_value(os.environ[name], name)
        if "env_file" in self.config:
            path = cwd / self.config["env_file"]
            if not path.is_file():
                raise BackendError(f"Missing credential file: {self.config['env_file']}")
            values = []
            for line in path.read_text(encoding="utf-8").splitlines():
                match = re.fullmatch(r"\s*(?:export\s+)?" + re.escape(name) + r"\s*=\s*(.*)", line)
                if match:
                    try:
                        tokens = shlex.split(match[1], comments=True, posix=True)
                    except ValueError:
                        raise BackendError(f"Invalid credential assignment for {name}") from None
                    if len(tokens) != 1 or not tokens[0]:
                        raise BackendError(f"Expected one nonempty credential value for {name}")
                    values.append(tokens[0])
            if len(values) == 1:
                return self._credential_value(values[0], name)
            if len(values) > 1:
                raise BackendError(f"Duplicate credential assignment for {name}")
        raise BackendError(f"Missing credential environment variable: {name}")

    def _opener(self):
        """Select the initial HTTP route without changing process or system proxy settings."""
        target = urllib.parse.urlsplit(self.url)
        mode = self.config.get("proxy_mode", "system")
        loopback = target.hostname in {"127.0.0.1", "localhost", "::1"}
        if loopback or mode == "direct":
            proxies = {}
            routing = {"proxy_mode": mode, "effective_route": "direct",
                       "reason": "loopback" if loopback else "explicit_direct", "proxy": None}
        else:
            proxies = urllib.request.getproxies()
            proxy_url = proxies.get(target.scheme)
            bypass = bool(proxy_url and urllib.request.proxy_bypass(target.netloc))
            routing = {"proxy_mode": mode, "effective_route": "proxy" if proxy_url and not bypass else "direct",
                       "reason": "system_bypass" if bypass else "system_proxy" if proxy_url else "no_system_proxy",
                       "proxy": None}
            if proxy_url and not bypass:
                try:
                    value = urllib.parse.urlsplit(proxy_url if "://" in proxy_url else "http://" + proxy_url)
                    routing["proxy"] = {"scheme": value.scheme, "host": value.hostname, "port": value.port}
                except ValueError:
                    routing["proxy"] = {"details_unavailable": True}
        # An explicit empty handler also disables macOS System Configuration proxy discovery.
        return urllib.request.build_opener(urllib.request.ProxyHandler(proxies)), routing

    def payload(self, prompt: str, schema: dict) -> dict:
        config = self.config
        payload = {"model": config["model"], "messages": [
            {"role": "user", "content": prompt + "\n\nRequired JSON Schema:\n" + json.dumps(schema)}],
            "stream": config.get("stream", False)}
        if payload["stream"]:
            payload["stream_options"] = {"include_usage": True}
        token_field = config.get("token_field", "max_tokens")
        if token_field not in {"max_tokens", "max_completion_tokens"}:
            raise ValueError("Invalid token_field")
        payload[token_field] = config.get("max_tokens", 8192)
        if "temperature" in config:
            payload["temperature"] = config["temperature"]
        if config.get("json_mode", True):
            payload["response_format"] = {"type": "json_object"}
        extra = config.get("extra", {})
        if set(extra) & {"messages", "model", "stream", "stream_options", "response_format", "max_tokens", "max_completion_tokens", "proxy_mode"}:
            raise ValueError("Chat extra cannot override routing, format, or token fields")
        payload.update(extra)
        return payload

    def complete(self, prompt: str, schema: dict, folder: Path, cwd: Path) -> dict:
        if self._closed.is_set():
            raise BackendError("Chat backend is closed; no further calls can start")
        config = self.config
        payload = self.payload(prompt, schema)
        key_env = config.get("api_key_env")
        key = self.credential(cwd)
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        opener, routing = self._opener()
        save_json(folder / "http_request.json", {"url": self.url, "body": payload, "api_key_env": key_env,
                                                "env_file": config.get("env_file"), "routing": routing})
        request = urllib.request.Request(self.url, json.dumps(payload).encode(), headers=headers)
        if self._closed.is_set():
            raise BackendError("Chat backend is closed; no further calls can start")
        incomplete, body = None, None
        try:
            with opener.open(request, timeout=config.get("timeout", 120)) as response:
                if payload["stream"]:
                    from .http_stream import ChatStreamError, read_chat_stream
                    try:
                        body = read_chat_stream(response, folder, key, cancelled=self._closed.is_set)
                    except ChatStreamError as exc:
                        raise BackendError(str(exc)) from exc
                else:
                    try:
                        received = response.read()
                    except http.client.IncompleteRead as exc:
                        # Preserve the bytes before deciding payload completeness.
                        received = exc.partial
                        incomplete = {"error_type": "IncompleteRead", "received_bytes": len(received),
                                      "expected_additional_bytes": exc.expected,
                                      "complete_payload_accepted": False}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            (folder / "http_error.txt").write_text(raw.replace(key, "[REDACTED]") if key else raw)
            raise BackendError(f"HTTP {exc.code}; see http_error.txt") from exc
        if body is None:
            if incomplete is not None:
                saved = received.replace(key.encode(), b"[REDACTED]") if key else received
                (folder / "http_partial_response.bin").write_bytes(saved)
                save_json(folder / "http_transport.json", incomplete)
            try:
                raw = received.decode("utf-8")
            except UnicodeDecodeError:
                if incomplete is not None:
                    raise BackendError("Truncated HTTP response is not complete UTF-8; partial bytes retained") from None
                raise
            raw = raw.replace(key, "[REDACTED]") if key else raw
            (folder / "http_response.json").write_text(raw)
            try:
                body = json.loads(raw)
            except json.JSONDecodeError:
                if incomplete is not None:
                    raise BackendError("Truncated HTTP response is not complete JSON; completion and usage are unknown") from None
                raise
        return parse_chat_response(body, folder, incomplete=incomplete)


def parse_chat_response(body, folder, *, incomplete=None):
    save_json(folder / "usage.json", body.get("usage"))
    choice = body["choices"][0]
    message = choice["message"]
    if choice.get("finish_reason") != "stop" or message.get("refusal") or message.get("tool_calls"):
        raise BackendError("Chat response is incomplete, refused, filtered, or contains tool calls")
    if incomplete is not None:
        usage = body.get("usage")
        fields = ("prompt_tokens", "completion_tokens", "total_tokens")
        if (not isinstance(usage, dict)
                or any(type(usage.get(name)) is not int or usage[name] < 0 for name in fields)
                or usage["total_tokens"] != usage["prompt_tokens"] + usage["completion_tokens"]):
            raise BackendError("Incomplete HTTP framing lacks consistent final token usage; completion is unconfirmed")
        incomplete["complete_payload_accepted"] = True
        save_json(folder / "http_transport.json", incomplete)
    content = message.get("content")
    if not isinstance(content, str) or not content.strip():
        raise BackendError("Chat response has no final text content")
    if content.strip().startswith("```") and content.strip().endswith("```"):
        content = "\n".join(content.strip().splitlines()[1:-1])
    return json.loads(content)


def make_backend(config: dict):
    if config.get("kind") != "chat":
        raise ValueError('Backend kind must be "chat"; use the batch command for OpenAI Batch API')
    return ChatBackend(config)
