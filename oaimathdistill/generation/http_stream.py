"""Record raw chat SSE and assemble only a finished response with final usage."""

from datetime import datetime, timezone
import http.client
import json
import time

from .core import save_json


class ChatStreamError(RuntimeError):
    """The stream does not establish a complete, attributable response."""


def read_chat_stream(response, folder, key="", *, cancelled=lambda: False):
    message = {"role": "assistant", "content": ""}
    metadata, usage, finish = {}, None, None
    done, accepted, events, byte_count, last_progress = False, False, 0, 0, 0
    pending = []

    def progress():
        nonlocal last_progress
        last_progress = time.monotonic()
        save_json(folder / "stream-progress.json", {
            "observed_at_utc": datetime.now(timezone.utc).isoformat(),
            "events": events, "received_bytes": byte_count, "finish_reason": finish,
            "usage_received": usage is not None, "done_received": done})

    def consume(data):
        nonlocal done, events, usage, finish
        if data == "[DONE]":
            done = True
            return
        try:
            chunk = json.loads(data)
        except json.JSONDecodeError as exc:
            raise ChatStreamError("Malformed SSE data; raw stream retained") from exc
        if not isinstance(chunk, dict) or chunk.get("error"):
            raise ChatStreamError("Provider error or invalid SSE object; raw stream retained")
        events += 1
        for name in ("id", "model", "created", "system_fingerprint"):
            if name in chunk:
                if name in metadata and metadata[name] != chunk[name]:
                    raise ChatStreamError("Conflicting response identity in SSE")
                metadata[name] = chunk[name]
        if chunk.get("usage") is not None:
            usage = chunk["usage"]
            save_json(folder / "usage.json", usage)
        choices = chunk.get("choices", [])
        if not isinstance(choices, list):
            raise ChatStreamError("Invalid SSE choices")
        for choice in choices:
            if not isinstance(choice, dict) or choice.get("index", 0) != 0:
                raise ChatStreamError("Only one SSE choice is supported")
            delta = choice.get("delta") or {}
            if not isinstance(delta, dict):
                raise ChatStreamError("Invalid SSE delta")
            if delta.get("role") not in (None, "assistant"):
                raise ChatStreamError("Unexpected SSE message role")
            if finish is not None and any(delta.get(name) for name in
                                           ("content", "reasoning_content", "refusal", "tool_calls")):
                raise ChatStreamError("SSE content arrived after the final choice")
            for name in ("content", "reasoning_content", "refusal"):
                value = delta.get(name)
                if value is not None:
                    if not isinstance(value, str):
                        raise ChatStreamError("Unexpected non-text SSE content")
                    message[name] = message.get(name, "") + value
            if delta.get("tool_calls"):
                message.setdefault("tool_calls", []).extend(delta["tool_calls"])
            reason = choice.get("finish_reason")
            if reason is not None:
                if finish is not None and finish != reason:
                    raise ChatStreamError("Conflicting SSE finish reasons")
                finish = reason

    try:
        with (folder / "http_response.sse").open("wb") as raw:
            while not done:
                if cancelled():
                    raise ChatStreamError("HTTP stream cancelled; remote completion is unconfirmed")
                try:
                    line = response.readline()
                except http.client.IncompleteRead as exc:
                    partial = exc.partial.replace(key.encode(), b"[REDACTED]") if key else exc.partial
                    raw.write(partial)
                    raw.flush()
                    byte_count += len(exc.partial)
                    raise ChatStreamError("HTTP stream ended mid-frame; completion is unconfirmed") from exc
                if not line:
                    break
                saved = line.replace(key.encode(), b"[REDACTED]") if key else line
                raw.write(saved)
                raw.flush()
                byte_count += len(line)
                try:
                    text = saved.decode("utf-8").rstrip("\r\n")
                except UnicodeDecodeError as exc:
                    raise ChatStreamError("Invalid UTF-8 in HTTP stream") from exc
                if text.startswith("data:"):
                    pending.append(text[5:].lstrip(" "))
                elif not text and pending:
                    consume("\n".join(pending))
                    pending = []
                if time.monotonic() - last_progress >= 5:
                    progress()
        if pending and not done:
            consume("\n".join(pending))
        if not done or finish is None:
            raise ChatStreamError("HTTP stream lacks a final choice or DONE marker; completion is unconfirmed")
        fields = ("prompt_tokens", "completion_tokens", "total_tokens")
        if (not isinstance(usage, dict)
                or any(type(usage.get(name)) is not int or usage[name] < 0 for name in fields)
                or usage["total_tokens"] != usage["prompt_tokens"] + usage["completion_tokens"]):
            raise ChatStreamError("HTTP stream lacks consistent final token usage")
        body = {**metadata, "object": "chat.completion", "choices": [
            {"index": 0, "finish_reason": finish, "message": message}], "usage": usage,
            "_oaimathdistill_assembly": {"source": "http_response.sse", "format": "chat-sse"}}
        save_json(folder / "http_response.json", body)
        accepted = finish == "stop" and not message.get("tool_calls") and not message.get("refusal")
        return body
    finally:
        progress()
        save_json(folder / "http_transport.json", {
            "format": "chat-sse", "raw_response": "http_response.sse", "events": events,
            "received_bytes": byte_count, "done_received": done, "finish_reason": finish,
            "usage_received": usage is not None,
            "complete_payload_accepted": accepted})
