import sys
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import make_sample  # noqa: E402

from erp_agent import MockERP  # noqa: E402


class FakeLLM:
    """Scripted stand-in for a chat model: returns the queued AIMessages in order
    and records what it was sent, so tests can check the agent loop without an API key."""

    def __init__(self, responses=None, structured=None):
        self.responses = list(responses or [])
        self.structured = structured
        self.calls = []

    def bind_tools(self, tools):
        self.tool_names = [t.name for t in tools]
        return self

    def invoke(self, messages):
        self.calls.append(messages)
        return self.responses.pop(0) if self.responses else AIMessage(content="done")

    def with_structured_output(self, schema, include_raw=False):
        llm = self

        class _S:
            def invoke(self, prompt):
                llm.calls.append(prompt)
                parsed = schema.model_validate(llm.structured)
                if include_raw:
                    raw = AIMessage(content="", usage_metadata={"input_tokens": 120, "output_tokens": 30,
                                                                "total_tokens": 150})
                    return {"raw": raw, "parsed": parsed, "parsing_error": None}
                return parsed

        return _S()


def tool_call(name, args, call_id="1"):
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


@pytest.fixture
def erp():
    return MockERP(":memory:")


@pytest.fixture
def sample_file(tmp_path):
    return str(make_sample.main(str(tmp_path / "sample.xlsx")))
