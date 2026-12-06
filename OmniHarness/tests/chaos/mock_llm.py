"""Deterministic OpenAI-compatible mock LLM for the showcase compose stack.

The script advances from the request's own message history: each assistant turn
already present means one scripted step has happened.  Two conversations at the
same step therefore get the same deterministic response, while concurrent runs
never share server-side state.  Nothing consults the wall clock, so a recorded
request can be replayed byte-for-byte.

Step script:
1. ``harness.exec`` -> harmless ``python -c "print('step-1')"``
2. ``harness.write_file`` -> ``notes/step-2.txt``
3. ``harness.exec`` -> ``sleep 5`` (the barge-in window)
4. ``harness.read_file`` -> read the file written in step 2
5. final assistant message with no tool calls
"""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

try:  # FastAPI is a runtime dependency of OmniHarness.
    from fastapi import FastAPI
except ModuleNotFoundError as exc:  # pragma: no cover - container always installs it
    raise RuntimeError("mock_llm requires fastapi") from exc

app = FastAPI(title="OmniHarness mock LLM", version="0.1.0")

_TOOL_STEPS: tuple[tuple[str, dict[str, Any]], ...] = (
    (
        "harness.exec",
        {
            "cmd": "python -c \"print('step-1')\"",
            "timeout_sec": 30,
        },
    ),
    (
        "harness.write_file",
        {
            "path": "notes/step-2.txt",
            "content": "step-2 written by mock-llm\n",
        },
    ),
    (
        "harness.exec",
        {
            "cmd": "sleep 5",
            "timeout_sec": 30,
        },
    ),
    (
        "harness.read_file",
        {"path": "notes/step-2.txt"},
    ),
)

_FINAL_CONTENT = "Showcase mock LLM complete after 4 scripted steps."


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="allow")

    role: str
    content: Any = None


class ChatCompletionRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    model: str = "mock-llm"
    messages: list[ChatMessage] = Field(default_factory=list)


def _assistant_turns(messages: list[ChatMessage]) -> int:
    """Count completed assistant turns in this conversation only."""
    return sum(1 for message in messages if message.role == "assistant")


def _token_count(messages: list[ChatMessage]) -> int:
    """Stable, coarse token estimate; deliberately independent of time."""
    encoded = [
        json.dumps(message.model_dump(mode="json"), sort_keys=True, default=str)
        for message in messages
    ]
    return max(1, sum(len(item) for item in encoded) // 4)


def _tool_call(step: int, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": f"call-mock-step-{step}",
        "type": "function",
        "function": {
            "name": name,
            "arguments": json.dumps(
                arguments, sort_keys=True, separators=(",", ":")
            ),
        },
    }


def _usage(prompt_tokens: int, completion_tokens: int) -> dict[str, int]:
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
    }


def build_completion(
    model: str, messages: list[ChatMessage]
) -> dict[str, Any]:
    """Return the scripted response for the next step of ``messages``."""
    step = min(_assistant_turns(messages), len(_TOOL_STEPS))
    prompt_tokens = _token_count(messages)

    if step < len(_TOOL_STEPS):
        name, arguments = _TOOL_STEPS[step]
        print(
            f"mock-llm step={step + 1} tool={name} "
            f"assistant_turns={_assistant_turns(messages)}",
            flush=True,
        )
        message: dict[str, Any] = {
            "role": "assistant",
            "content": None,
            "tool_calls": [_tool_call(step + 1, name, arguments)],
        }
        finish_reason = "tool_calls"
        completion_tokens = 12
    else:
        print(
            f"mock-llm step=final assistant_turns={_assistant_turns(messages)}",
            flush=True,
        )
        message = {"role": "assistant", "content": _FINAL_CONTENT}
        finish_reason = "stop"
        completion_tokens = 10

    return {
        # Deterministic ids and timestamps keep replay and assertions stable.
        "id": f"chatcmpl-mock-step-{step + 1}",
        "object": "chat.completion",
        "created": 0,
        "model": model or "mock-llm",
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": finish_reason,
            }
        ],
        "usage": _usage(prompt_tokens, completion_tokens),
    }


@app.get("/health")
def health() -> dict[str, Any]:
    return {"status": "ok", "service": "mock-llm", "steps": len(_TOOL_STEPS)}


@app.post("/v1/chat/completions")
def chat_completions(body: ChatCompletionRequest) -> dict[str, Any]:
    return build_completion(body.model, body.messages)
