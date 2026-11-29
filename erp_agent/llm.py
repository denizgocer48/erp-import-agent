"""LLM factory with per-task model routing, plus token accounting.

Column mapping is a short classification task, so it goes to a fast, cheap model. Repairing rows is a
multi-step tool-calling task, so it goes to the stronger model. Both are configurable, and with no API
key the agent still runs, using only the deterministic paths.
"""

from __future__ import annotations

import os

DEFAULT_MODELS = {
    "repair": ("ERP_AGENT_MODEL", "claude-sonnet-5-5"),
    "mapping": ("ERP_AGENT_FAST_MODEL", "claude-haiku-5-5"),
}


def model_for(task: str) -> str:
    env, default = DEFAULT_MODELS.get(task, DEFAULT_MODELS["repair"])
    return os.getenv(env, default)


def get_llm(task: str = "repair"):
    if not os.getenv("ANTHROPIC_API_KEY"):
        return None
    from langchain_anthropic import ChatAnthropic

    # No temperature: current Claude models reject non-default sampling parameters.
    return ChatAnthropic(model=model_for(task), max_tokens=16000)


def model_name(llm) -> str:
    return getattr(llm, "model", None) or getattr(llm, "model_name", None) or type(llm).__name__


def record_usage(usage: dict, llm, message) -> None:
    """Add one model call to a {calls, input_tokens, output_tokens} accumulator."""
    meta = getattr(message, "usage_metadata", None) or {}
    usage["model"] = model_name(llm)
    usage["calls"] = usage.get("calls", 0) + 1
    usage["input_tokens"] = usage.get("input_tokens", 0) + int(meta.get("input_tokens", 0) or 0)
    usage["output_tokens"] = usage.get("output_tokens", 0) + int(meta.get("output_tokens", 0) or 0)
