import asyncio
import json
import threading
import types
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, AsyncIterator

import pytest

from pocket_brain.config import Settings
from pocket_brain.services import build_llm
from pocket_brain.services.llm import INTERRUPTED_MARK, AgentSdkLLM, EchoLLM, NullLLM, OpenAICompatLLM


# ------------------------------------------------------------------ echo

@pytest.mark.asyncio
async def test_echo_conversation_streams_and_keeps_history():
    conv = EchoLLM().conversation("sys")
    deltas = [d async for d in conv.ask("ping")]
    assert "".join(deltas) == "You said: ping"
    assert [m["role"] for m in conv.history] == ["user", "assistant"]
    assert (await EchoLLM().complete_json("s", "one two three four five", {}))["title"] == "one two three four"


@pytest.mark.asyncio
async def test_echo_interruption_marks_history():
    conv = EchoLLM().conversation("sys")
    agen = conv.ask("a long question")
    assert await agen.__anext__() == "You"
    await conv.interrupt()
    await agen.aclose()
    assert conv.history[-1]["content"].endswith(INTERRUPTED_MARK)


def test_build_llm_selects_by_provider():
    s = Settings()
    s.llm_provider = "echo"
    assert isinstance(build_llm(s), EchoLLM)
    s.llm_provider = "none"
    assert isinstance(build_llm(s), NullLLM)
    s.llm_provider = "bogus"
    with pytest.raises(ValueError):
        build_llm(s)


# --------------------------------------------------- OpenAI-compatible API

class _Handler(BaseHTTPRequestHandler):
    calls: list[dict[str, Any]] = []
    reply_words = ["Hello", " there.", " How", " are", " you?"]
    json_attempts = 0
    stream_error: Any = None            # when set, the stream carries an error object instead of words

    def log_message(self, *args: Any) -> None:  # quiet
        return None

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length) or b"{}")
        _Handler.calls.append(body)
        if body.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            if _Handler.stream_error is not None:
                self.wfile.write(f"data: {json.dumps({'error': _Handler.stream_error})}\n\n".encode())
                self.wfile.write(b"data: [DONE]\n\n")
                return
            for word in self.reply_words:
                chunk = {"choices": [{"delta": {"content": word}}]}
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                self.wfile.flush()
            self.wfile.write(b"data: [DONE]\n\n")
            return
        if "response_format" in body:
            _Handler.json_attempts += 1
            self.send_response(400)
            self.end_headers()
            self.wfile.write(b'{"error": "response_format unsupported"}')
            return
        content = '```json\n{"title": "T", "summary": "S", "action_items": ["a"]}\n```'
        if "not valid JSON" in body["messages"][-1]["content"]:
            content = '{"title": "T2", "summary": "S", "action_items": []}'
        elif _Handler.json_attempts == 2:
            content = "sorry, no"
        payload = {"choices": [{"message": {"role": "assistant", "content": content}}]}
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(payload).encode())


@pytest.fixture
def fake_openai_server():
    _Handler.calls = []
    _Handler.json_attempts = 0
    _Handler.stream_error = None
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.asyncio
async def test_openai_compat_streams_deltas_and_history(fake_openai_server):
    llm = OpenAICompatLLM(fake_openai_server, "test-model", "key-1")
    conv = llm.conversation("be brief")
    deltas = [d async for d in conv.ask("hi")]
    assert "".join(deltas) == "Hello there. How are you?"
    sent = _Handler.calls[-1]
    assert sent["model"] == "test-model" and sent["messages"][0] == {"role": "system", "content": "be brief"}
    assert conv.history == [{"role": "user", "content": "hi"},
                            {"role": "assistant", "content": "Hello there. How are you?"}]
    deltas = [d async for d in conv.ask("again")]
    assert len(_Handler.calls[-1]["messages"]) == 4         # system + 3 turns
    await llm.close()


@pytest.mark.asyncio
async def test_openai_compat_complete_json_falls_back_to_plain_prompt(fake_openai_server):
    llm = OpenAICompatLLM(fake_openai_server, "m")
    data = await llm.complete_json("sys", "transcript", {"type": "object"})
    assert data["title"] == "T" and data["action_items"] == ["a"]
    # second time the plain answer is not JSON: one retry asks again
    data = await llm.complete_json("sys", "transcript", {"type": "object"})
    assert data["title"] == "T2"
    await llm.close()


# --------------------------------------------------------------- Agent SDK

def make_sdk_stub(deltas: list[str], structured: dict[str, Any] | None) -> types.SimpleNamespace:
    class TextBlock:
        def __init__(self, text: str) -> None:
            self.text = text

    class AssistantMessage:
        def __init__(self, content: list[Any]) -> None:
            self.content = content

    class StreamEvent:
        def __init__(self, event: dict[str, Any]) -> None:
            self.event = event

    class ResultMessage:
        def __init__(self, result: str = "", structured_output: Any = None, is_error: bool = False) -> None:
            self.result, self.structured_output, self.is_error = result, structured_output, is_error

    class ClaudeAgentOptions:
        def __init__(self, system_prompt: str = "", include_partial_messages: bool = False, tools: Any = None,
                     allowed_tools: Any = None, max_turns: int = 0, output_format: Any = None, env: Any = None,
                     model: Any = None) -> None:
            self.system_prompt = system_prompt
            self.include_partial_messages = include_partial_messages
            self.output_format = output_format
            self.env = env

    class ClaudeSDKClient:
        instances: list["ClaudeSDKClient"] = []

        def __init__(self, options: Any) -> None:
            self.options = options
            self.connected = False
            self.queries: list[str] = []
            self.interrupted = False
            ClaudeSDKClient.instances.append(self)

        async def connect(self) -> None:
            self.connected = True

        async def disconnect(self) -> None:
            self.connected = False

        async def query(self, text: str) -> None:
            self.queries.append(text)

        async def interrupt(self) -> None:
            self.interrupted = True

        async def receive_response(self) -> AsyncIterator[Any]:
            for d in deltas:
                yield StreamEvent({"type": "content_block_delta", "delta": {"type": "text_delta", "text": d}})
                await asyncio.sleep(0)
            yield AssistantMessage([TextBlock("".join(deltas))])
            yield ResultMessage(result="".join(deltas))

    async def query(prompt: str, options: Any) -> AsyncIterator[Any]:
        yield AssistantMessage([TextBlock('{"title": "from text"}')])
        yield ResultMessage(result='{"title": "from text"}', structured_output=structured)

    return types.SimpleNamespace(TextBlock=TextBlock, AssistantMessage=AssistantMessage, StreamEvent=StreamEvent,
                                 ResultMessage=ResultMessage, ClaudeAgentOptions=ClaudeAgentOptions,
                                 ClaudeSDKClient=ClaudeSDKClient, query=query)


@pytest.mark.asyncio
async def test_agent_sdk_streams_text_deltas_once_and_keeps_history():
    sdk = make_sdk_stub(["Hi", " there."], {"title": "structured"})
    llm = AgentSdkLLM("some-model", sdk=sdk)
    conv = llm.conversation("sys")
    deltas = [d async for d in conv.ask("hello")]
    assert deltas == ["Hi", " there."]                      # the full message is not repeated
    client = sdk.ClaudeSDKClient.instances[0]
    assert client.connected and client.queries == ["hello"]
    assert client.options.system_prompt == "sys" and client.options.include_partial_messages is True
    assert client.options.env == {"CLAUDE_CODE_SKIP_PROMPT_HISTORY": "1"}
    assert conv.history[-1] == {"role": "assistant", "content": "Hi there."}
    await conv.interrupt()
    assert client.interrupted
    await conv.reset()
    assert conv.history == [] and not client.connected


@pytest.mark.asyncio
async def test_agent_sdk_complete_json_prefers_structured_output():
    sdk = make_sdk_stub([], {"title": "structured"})
    llm = AgentSdkLLM(sdk=sdk)
    assert await llm.complete_json("s", "u", {"type": "object"}) == {"title": "structured"}
    sdk2 = make_sdk_stub([], None)
    assert await AgentSdkLLM(sdk=sdk2).complete_json("s", "u", {}) == {"title": "from text"}
