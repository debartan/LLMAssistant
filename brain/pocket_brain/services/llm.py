"""The model interface. Two operations are all the apps need: a streaming
conversation and a one-shot JSON completion. Adapters:

- ``EchoLLM``: no model, repeats the question (the whole voice pipeline
  runs offline with it).
- ``OpenAICompatLLM``: any ``/v1/chat/completions`` endpoint that streams,
  such as Ollama (the default base URL) or a hosted provider.
- ``AgentSdkLLM``: the Claude Agent SDK, which uses the machine's Claude
  Code login. Imported lazily.

The choice is ``LLM_PROVIDER`` in the settings; never an app change.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import os
from typing import Any, AsyncIterator, Protocol

from ..util.text import strip_code_fence

log = logging.getLogger(__name__)

INTERRUPTED_MARK = " [interrupted]"


class Conversation(Protocol):
    history: list[dict[str, Any]]

    def ask(self, user_text: str) -> AsyncIterator[str]: ...

    async def interrupt(self) -> None: ...

    async def reset(self) -> None: ...

    async def close(self) -> None: ...


class LLM(Protocol):
    name: str

    def conversation(self, system: str) -> Conversation: ...

    async def complete_json(self, system: str, user_text: str, schema: dict[str, Any], *,
                            max_tokens: int = 4096) -> dict[str, Any]: ...


# ---------------------------------------------------------------- echo

class EchoConversation:
    """Replies with the question, one word at a time, so the whole voice
    pipeline can be exercised without any model."""

    def __init__(self, delay_s: float = 0.0) -> None:
        self.history: list[dict[str, Any]] = []
        self.delay_s = delay_s
        self._interrupted = False

    async def ask(self, user_text: str) -> AsyncIterator[str]:
        self._interrupted = False
        self.history.append({"role": "user", "content": user_text})
        reply = f"You said: {user_text}"
        parts: list[str] = []
        try:
            for i, word in enumerate(reply.split(" ")):
                if self._interrupted:
                    break
                piece = word if i == 0 else " " + word
                parts.append(word)
                yield piece
                if self.delay_s:
                    await asyncio.sleep(self.delay_s)
        finally:
            spoken = " ".join(parts)
            if self._interrupted or len(parts) < len(reply.split(" ")):
                if spoken:
                    self.history.append({"role": "assistant", "content": spoken + INTERRUPTED_MARK})
                else:
                    self.history.pop()
            else:
                self.history.append({"role": "assistant", "content": reply})

    async def interrupt(self) -> None:
        self._interrupted = True

    async def reset(self) -> None:
        self.history = []

    async def close(self) -> None:
        return None


class EchoLLM:
    name = "echo"

    def __init__(self, delay_s: float = 0.0) -> None:
        self.delay_s = delay_s

    def conversation(self, system: str) -> EchoConversation:
        return EchoConversation(self.delay_s)

    async def complete_json(self, system: str, user_text: str, schema: dict[str, Any], *,
                            max_tokens: int = 4096) -> dict[str, Any]:
        words = user_text.split()
        return {"title": " ".join(words[:4]) or "Untitled", "summary": user_text[:200], "action_items": []}


class NullLLM:
    name = "none"

    def conversation(self, system: str) -> Conversation:
        raise RuntimeError("no language model configured (LLM_PROVIDER=none)")

    async def complete_json(self, system: str, user_text: str, schema: dict[str, Any], *,
                            max_tokens: int = 4096) -> dict[str, Any]:
        raise RuntimeError("no language model configured (LLM_PROVIDER=none)")


# ----------------------------------------------------- OpenAI-compatible

def _parse_json_reply(text: str) -> dict[str, Any]:
    data = json.loads(strip_code_fence(text))
    if not isinstance(data, dict):
        raise ValueError("model did not return a JSON object")
    return data


def _error_text(err: Any) -> str:
    """The message of an OpenAI-style ``error`` object (dict) or Ollama-style string."""
    msg = err.get("message") if isinstance(err, dict) else err
    return str(msg or "model error")


class OpenAICompatConversation:
    def __init__(self, llm: "OpenAICompatLLM", system: str) -> None:
        self.llm = llm
        self.system = system
        self.history: list[dict[str, Any]] = []
        self._interrupted = False
        self._response: Any = None

    async def ask(self, user_text: str) -> AsyncIterator[str]:
        self._interrupted = False
        self.history.append({"role": "user", "content": user_text})
        messages = [{"role": "system", "content": self.system}] + self.history
        body = {"model": self.llm.model, "messages": messages, "stream": True}
        parts: list[str] = []
        try:
            async with self.llm.client.stream("POST", self.llm.chat_url, json=body,
                                              headers=self.llm.headers, timeout=self.llm.timeout) as resp:
                self._response = resp
                resp.raise_for_status()
                async for line in resp.aiter_lines():
                    if self._interrupted:
                        break
                    if not line.startswith("data:"):
                        continue
                    payload = line[5:].strip()
                    if payload == "[DONE]":
                        break
                    try:
                        chunk = json.loads(payload)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(chunk, dict):
                        continue
                    err = chunk.get("error")
                    if err:                           # a failure after the 200: say so instead of going quiet
                        raise RuntimeError(_error_text(err))
                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    delta = (choices[0].get("delta") or {}).get("content")
                    if delta:
                        parts.append(delta)
                        yield delta
        except (asyncio.CancelledError, GeneratorExit):
            # Cancelled while awaiting the network, or closed without
            # interrupt(): what we have is a truncated reply, record it so.
            self._interrupted = True
            raise
        finally:
            self._response = None
            reply = "".join(parts)
            if self._interrupted:
                if reply:
                    self.history.append({"role": "assistant", "content": reply + INTERRUPTED_MARK})
                else:
                    self.history.pop()
            elif reply:
                self.history.append({"role": "assistant", "content": reply})
            else:
                self.history.pop()

    async def interrupt(self) -> None:
        self._interrupted = True
        resp = self._response
        if resp is not None:
            with contextlib.suppress(Exception):
                await resp.aclose()

    async def reset(self) -> None:
        self.history = []

    async def close(self) -> None:
        await self.interrupt()


class OpenAICompatLLM:
    """``/v1/chat/completions`` with streaming (Ollama, vLLM, hosted APIs)."""

    name = "openai_compat"

    def __init__(self, base_url: str = "http://localhost:11434", model: str = "", api_key: str = "",
                 *, timeout: float = 120.0, client: Any = None) -> None:
        import httpx  # optional dependency

        self.base_url = base_url.rstrip("/")
        self.model = model or "llama3.2"
        self.timeout = timeout
        self.headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self.client = client or httpx.AsyncClient()

    @property
    def chat_url(self) -> str:
        return f"{self.base_url}/v1/chat/completions"

    def conversation(self, system: str) -> OpenAICompatConversation:
        return OpenAICompatConversation(self, system)

    async def _chat(self, messages: list[dict[str, Any]], **extra: Any) -> str:
        body = {"model": self.model, "messages": messages, "stream": False, **extra}
        resp = await self.client.post(self.chat_url, json=body, headers=self.headers, timeout=self.timeout)
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict) and data.get("error") and not data.get("choices"):
            raise RuntimeError(_error_text(data["error"]))
        return str(((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "")

    async def complete_json(self, system: str, user_text: str, schema: dict[str, Any], *,
                            max_tokens: int = 4096) -> dict[str, Any]:
        messages = [{"role": "system", "content": system}, {"role": "user", "content": user_text}]
        fmt = {"type": "json_schema", "json_schema": {"name": "output", "schema": schema, "strict": True}}
        try:
            text = await self._chat(messages, response_format=fmt, max_tokens=max_tokens)
            return _parse_json_reply(text)
        except Exception as exc:
            log.info("structured output unsupported or invalid (%s); asking in plain text", exc)
        prompt = (f"{user_text}\n\nAnswer with a single JSON object matching this JSON Schema and nothing else:\n"
                  f"{json.dumps(schema)}")
        messages = [{"role": "system", "content": system}, {"role": "user", "content": prompt}]
        text = await self._chat(messages, max_tokens=max_tokens)
        try:
            return _parse_json_reply(text)
        except Exception:
            messages.append({"role": "assistant", "content": text})
            messages.append({"role": "user", "content": "That was not valid JSON. Reply with only the JSON object."})
            text = await self._chat(messages, max_tokens=max_tokens)
            return _parse_json_reply(text)

    async def close(self) -> None:
        with contextlib.suppress(Exception):
            await self.client.aclose()


# ------------------------------------------------------------ Agent SDK

def _filter_kwargs(cls: Any, kwargs: dict[str, Any]) -> dict[str, Any]:
    """Keep only the keyword arguments ``cls`` accepts (SDK versions differ)."""
    try:
        params = inspect.signature(cls).parameters
    except (TypeError, ValueError):
        return kwargs
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return kwargs
    return {k: v for k, v in kwargs.items() if k in params}


def _text_delta(event: Any) -> str | None:
    """The text of a raw ``content_block_delta`` stream event, else None."""
    raw = getattr(event, "event", None)
    if not isinstance(raw, dict) or raw.get("type") != "content_block_delta":
        return None
    delta = raw.get("delta") or {}
    if delta.get("type") == "text_delta":
        return str(delta.get("text") or "")
    return None


DRAIN_TIMEOUT_S = 5.0


class AgentSdkConversation:
    def __init__(self, llm: "AgentSdkLLM", system: str) -> None:
        self.llm = llm
        self.system = system
        self.history: list[dict[str, Any]] = []
        self._client: Any = None
        self._interrupted = False
        self._dirty = False       # a query was sent whose ResultMessage has not been read

    async def _connect(self) -> Any:
        if self._client is None:
            sdk = self.llm.sdk
            options = self.llm.options(system_prompt=self.system, include_partial_messages=True)
            self._client = sdk.ClaudeSDKClient(options=options)
            await self._client.connect()
        return self._client

    async def _drain(self, client: Any) -> None:
        """Read the rest of an abandoned turn. The SDK buffers every message
        of the subprocess in one stream per client, so an unread
        ResultMessage would end the next turn before it starts."""
        sdk = self.llm.sdk
        try:
            async with asyncio.timeout(DRAIN_TIMEOUT_S):
                async for message in client.receive_response():
                    if isinstance(message, sdk.ResultMessage):
                        break
        except Exception:
            log.warning("could not drain the interrupted turn; restarting the model session")
            await self.close()        # loses the conversation context, but the next turn is clean
        self._dirty = False

    async def ask(self, user_text: str) -> AsyncIterator[str]:
        sdk = self.llm.sdk
        self._interrupted = False
        self.history.append({"role": "user", "content": user_text})
        client = await self._connect()
        if self._dirty:
            await self._drain(client)
            client = await self._connect()           # _drain may have closed it
        await client.query(user_text)
        self._dirty = True
        parts: list[str] = []
        streamed = False
        finished = False
        try:
            async for message in client.receive_response():
                if self._interrupted:
                    break
                delta = _text_delta(message)
                if delta is not None:
                    if delta:
                        streamed = True
                        parts.append(delta)
                        yield delta
                    continue
                if isinstance(message, sdk.AssistantMessage) and not streamed:
                    for block in getattr(message, "content", []) or []:
                        text = getattr(block, "text", None)
                        if isinstance(text, str) and text:
                            parts.append(text)
                            yield text
                elif isinstance(message, sdk.ResultMessage):
                    finished = True
                    if getattr(message, "is_error", False):
                        raise RuntimeError(str(getattr(message, "result", "model error")))
                    break
        except (asyncio.CancelledError, GeneratorExit):
            self._interrupted = True                  # a truncated reply, record it so
            raise
        finally:
            self._dirty = not finished
            reply = "".join(parts)
            if self._interrupted:
                if reply:
                    self.history.append({"role": "assistant", "content": reply + INTERRUPTED_MARK})
                else:
                    self.history.pop()
            elif reply:
                self.history.append({"role": "assistant", "content": reply})
            else:
                self.history.pop()

    async def interrupt(self) -> None:
        self._interrupted = True
        if self._client is not None:
            with contextlib.suppress(Exception):
                await self._client.interrupt()

    async def reset(self) -> None:
        self.history = []
        await self.close()

    async def close(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            with contextlib.suppress(Exception):
                await client.disconnect()


class AgentSdkLLM:
    """Claude through the Claude Agent SDK (``pip install claude-agent-sdk``),
    authenticated by the Claude Code login of the user running the brain."""

    name = "agent_sdk"

    def __init__(self, model: str = "", *, sdk: Any = None) -> None:
        if sdk is None:
            import claude_agent_sdk as sdk  # optional dependency
        self.sdk = sdk
        self.model = model or None

    def options(self, **kw: Any) -> Any:
        base: dict[str, Any] = dict(tools=[], allowed_tools=[], max_turns=1, setting_sources=[],
                                    permission_mode="dontAsk", env={"CLAUDE_CODE_SKIP_PROMPT_HISTORY": "1"})
        if self.model:
            base["model"] = self.model
        base.update(kw)
        return self.sdk.ClaudeAgentOptions(**_filter_kwargs(self.sdk.ClaudeAgentOptions, base))

    def conversation(self, system: str) -> AgentSdkConversation:
        return AgentSdkConversation(self, system)

    async def complete_json(self, system: str, user_text: str, schema: dict[str, Any], *,
                            max_tokens: int = 4096) -> dict[str, Any]:
        options = self.options(system_prompt=system, output_format={"type": "json_schema", "schema": schema})
        last_text = ""
        async for message in self.sdk.query(prompt=user_text, options=options):
            if isinstance(message, self.sdk.ResultMessage):
                structured = getattr(message, "structured_output", None)
                if isinstance(structured, dict):
                    return structured
                if getattr(message, "is_error", False):
                    raise RuntimeError(str(getattr(message, "result", "model error")))
                result = getattr(message, "result", None)
                if isinstance(result, str) and result:
                    last_text = result
            elif isinstance(message, self.sdk.AssistantMessage):
                for block in getattr(message, "content", []) or []:
                    text = getattr(block, "text", None)
                    if isinstance(text, str) and text:
                        last_text = text
        return _parse_json_reply(last_text)


__all__ = ["LLM", "Conversation", "EchoLLM", "EchoConversation", "NullLLM", "OpenAICompatLLM",
           "AgentSdkLLM", "INTERRUPTED_MARK"]
