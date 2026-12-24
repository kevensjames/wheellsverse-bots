"""Main router. Chooses an adapter based on intent + spend state."""
from __future__ import annotations

import json
import logging
import time
import uuid
from typing import TYPE_CHECKING, Iterator

from app.services.router.adapters.base import Adapter, calculate_cost
from app.services.router.intent import classify_intent
from app.services.router.spend_tracker import SpendTracker
from app.services.router.types import CompletionResult, Intent, to_message_dicts

if TYPE_CHECKING:
    from app.services.tools.base import ToolContext
    from app.services.tools.registry import ToolRegistry

logger = logging.getLogger(__name__)


REQUIRED_ADAPTERS = frozenset({"openai"})
TOOL_CAPABLE_ADAPTERS = frozenset({"openai", "anthropic"})
DEFAULT_MAX_TOOL_ITERS = 5

# Adapters that don't expose OpenAI-style tool_calls. If the chat loop
# needs tools, we must NOT route to these — the request would silently
# return text instead of a tool invocation, breaking the loop.
TOOL_INCAPABLE_ADAPTERS = frozenset({"cloudflare", "perplexity", "ollama"})


class Router:
    def __init__(
        self,
        adapters: dict[str, Adapter],
        spend_tracker: SpendTracker,
    ):
        # Prod requires the openai fallback tier. Local/staging may run on ollama
        # alone via an EXPLICIT opt-in (KAI_LLM_ALLOW_LOCAL_ONLY=1) — so we no
        # longer need a placeholder OpenAI credential just to construct. Default
        # (flag unset) keeps the production requirement unchanged.
        import os as _os
        allow_local_only = _os.getenv("KAI_LLM_ALLOW_LOCAL_ONLY", "").strip().lower() \
            in ("1", "true", "yes", "on")
        required = frozenset() if allow_local_only else REQUIRED_ADAPTERS
        missing = required - set(adapters.keys())
        if missing:
            raise ValueError(f"missing adapters: {missing}")
        if not adapters:
            raise ValueError("router: no adapters configured")
        self.adapters = adapters
        self.spend = spend_tracker

    def _get(self, preferred: str, *, reason: str) -> Adapter:
        """Return the preferred adapter, falling back to openai when it
        isn't configured. Lets the router survive in degraded deployments
        (e.g. Perplexity/Ollama unset) without crashing the chat endpoint."""
        if preferred in self.adapters:
            return self.adapters[preferred]
        logger.warning(
            "router: %s preferred (%s) not configured — falling back to openai",
            reason, preferred,
        )
        return self.adapters["openai"]

    def _runtime_fallback(self, failed: Adapter) -> Adapter | None:
        """When a LOCAL adapter (ollama) fails at runtime — a timeout, a
        connection refusal, a wedged model — return the cloud adapter to retry
        on, or None when there's no distinct fallback.

        This is the runtime complement to ``_get``: ``_get`` covers "Ollama
        isn't configured", this covers "Ollama is configured but unresponsive".
        Together they make prefer_local genuinely fail-soft — critical now that
        local is the operator's default, since a hung local model must never
        hang the chat; it should just be slower, then yield to cloud."""
        if (
            failed.name == "ollama"
            and "openai" in self.adapters
            and self.adapters["openai"] is not failed
        ):
            return self.adapters["openai"]
        return None

    def _next_tool_brain(self, tried: set[str]) -> Adapter | None:
        """Next configured TOOL-CAPABLE adapter not yet tried this turn — for
        failing a tool loop over to the other cloud brain (e.g. OpenAI 429 →
        Anthropic) so tool-calling survives one provider being down."""
        for name in ("anthropic", "openai"):
            if name not in tried and name in self.adapters:
                return self.adapters[name]
        return None

    def _stream_fallback(self, failed: Adapter, tried: set[str]) -> Adapter | None:
        """Next adapter for a stream that failed before its first token: the other
        cloud brain, then local. A failed LOCAL stream gets none, because local is
        chosen on request or once the daily cap is reached, and neither may turn
        into cloud spend."""
        if failed.name == "ollama":
            return None
        alt = self._next_tool_brain(tried)
        if alt is None and "ollama" not in tried:
            alt = self.adapters.get("ollama")
        return alt

    def _log_failure_safe(self, *, user_id, adapter: Adapter, error: str) -> None:
        """Record an adapter failure DURABLY, best-effort. On a terminal failure
        the request transaction is rolled back (get_db closes without commit), so
        writing the failure row on the shared request Session would be erased —
        losing the only evidence that execution was attempted. We therefore write
        it on an ISOLATED short-lived Session that commits immediately. A logging
        hiccup must NEVER defeat the runtime fallback or mask the original adapter
        error — so swallow logging errors here."""
        try:
            from app.database import SessionLocal
            s = SessionLocal()
            try:
                SpendTracker(s).log_call(
                    user_id=user_id, adapter=adapter.name, model=adapter.model,
                    success=False, error_message=error,
                )
                s.commit()
            finally:
                s.close()
        except Exception as log_err:  # pragma: no cover - defensive
            logger.warning("router: durable failure-log swallowed: %s", log_err)

    def select(
        self,
        intent: Intent,
        user_id: uuid.UUID,
        prefer_local: bool = False,
    ) -> Adapter:
        if prefer_local:
            logger.info("routing to ollama (prefer_local)")
            return self._get("ollama", reason="prefer_local")

        if self.spend.over_daily_cap(user_id):
            logger.warning("user %s over daily cap — routing to ollama", user_id)
            return self._get("ollama", reason="over_daily_cap")

        if intent == Intent.CODE:
            return self._get("anthropic", reason="intent=code")
        if intent == Intent.REALTIME:
            return self._get("perplexity", reason="intent=realtime")
        if intent == Intent.SIMPLE:
            return self._get("cloudflare", reason="intent=simple")
        return self.adapters["openai"]

    def complete(
        self,
        *,
        user_id: uuid.UUID,
        messages: list[dict],
        prefer_local: bool = False,
        max_tokens: int = 1024,
        temperature: float = 0.7,
        system: str | None = None,
    ) -> CompletionResult:
        msgs = to_message_dicts(messages)
        user_last = next(
            (m["content"] for m in reversed(msgs) if m["role"] == "user"), ""
        )
        intent = classify_intent(user_last)
        adapter = self.select(intent, user_id, prefer_local)

        logger.info(
            "routing: intent=%s adapter=%s model=%s",
            intent.value, adapter.name, adapter.model,
        )

        try:
            result = adapter.complete(
                msgs, max_tokens=max_tokens, temperature=temperature, system=system
            )
        except Exception as e:
            self._log_failure_safe(user_id=user_id, adapter=adapter, error=str(e))
            fb = self._runtime_fallback(adapter)
            if fb is None:
                raise
            logger.warning(
                "router: local adapter %s failed (%s) — retrying on %s",
                adapter.name, e, fb.name,
            )
            adapter = fb
            try:
                result = adapter.complete(
                    msgs, max_tokens=max_tokens, temperature=temperature, system=system
                )
            except Exception as e2:
                self._log_failure_safe(user_id=user_id, adapter=adapter, error=str(e2))
                raise

        self.spend.log_result(user_id, result)
        return result

    def stream(
        self,
        *,
        user_id: uuid.UUID,
        messages: list[dict],
        prefer_local: bool = False,
        max_tokens: int = 1024,
        temperature: float = 0.7,
        system: str | None = None,
    ) -> Iterator[str]:
        """Streaming variant. Token counts are post-hoc estimated (chars/4)
        because not every provider returns usage cleanly during streaming.
        """
        msgs = to_message_dicts(messages)
        user_last = next(
            (m["content"] for m in reversed(msgs) if m["role"] == "user"), ""
        )
        intent = classify_intent(user_last)
        adapter = self.select(intent, user_id, prefer_local)

        logger.info(
            "streaming: intent=%s adapter=%s model=%s",
            intent.value, adapter.name, adapter.model,
        )

        start = time.time()
        collected: list[str] = []
        tried = {adapter.name}
        while True:
            try:
                for delta in adapter.stream(
                    msgs, max_tokens=max_tokens, temperature=temperature, system=system
                ):
                    collected.append(delta)
                    yield delta
                break
            except Exception as e:
                # durable: the request tx rolls back on this raise — isolate the write
                self._log_failure_safe(user_id=user_id, adapter=adapter, error=str(e))
                # Same failover as chat(), but only while nothing has reached the
                # reader: a second brain can't continue another one's half answer.
                alt = None if collected else self._stream_fallback(adapter, tried)
                if alt is None:
                    raise
                logger.warning(
                    "stream: %s failed (%s) — failing over to %s",
                    adapter.name, e, alt.name,
                )
                tried.add(alt.name)
                adapter = alt

        total_text = "".join(collected)
        out_tokens = max(1, len(total_text) // 4)
        in_tokens = sum(len(m["content"]) // 4 for m in msgs)
        self.spend.log_call(
            user_id=user_id,
            adapter=adapter.name,
            model=adapter.model,
            input_tokens=in_tokens,
            output_tokens=out_tokens,
            cost_usd=calculate_cost(adapter.model, in_tokens, out_tokens),
            latency_ms=int((time.time() - start) * 1000),
            success=True,
            metadata={"streamed": True, "estimated_tokens": True},
        )

    def chat(
        self,
        *,
        user_id: uuid.UUID,
        messages: list[dict],
        tool_registry: "ToolRegistry | None" = None,
        tool_context: "ToolContext | None" = None,
        prefer_local: bool = False,
        max_tokens: int = 1024,
        temperature: float = 0.7,
        system: str | None = None,
        max_tool_iters: int = DEFAULT_MAX_TOOL_ITERS,
    ) -> CompletionResult:
        """Orchestrated chat with optional tool loop.

        Routes to the selected adapter (same rules as complete()). When the
        adapter supports tools (openai/anthropic) and a registry is provided,
        passes the schema and runs a tool loop up to ``max_tool_iters``. Each
        LLM turn logs to ``llm_call_log``. Returns the final CompletionResult
        (one with empty ``tool_calls``).
        """
        from app.services.tools.base import ToolLoopExceededError

        if tool_registry is not None and tool_context is None:
            raise ValueError("tool_context required when tool_registry is provided")

        msgs = to_message_dicts(list(messages))
        user_last = next(
            (m["content"] for m in reversed(msgs) if m["role"] == "user"), ""
        )
        intent = classify_intent(user_last)
        adapter = self.select(intent, user_id, prefer_local)

        # Guard: SIMPLE intent routes to cloudflare for cost savings, but
        # cloudflare silently drops tools=. If a tool registry was provided
        # AND the selected adapter is tool-incapable, swap to openai so the
        # tool loop can actually work. Cost penalty is acceptable because
        # the caller explicitly opted into tools.
        if (
            tool_registry is not None
            and adapter.name in TOOL_INCAPABLE_ADAPTERS
            and "openai" in self.adapters
        ):
            logger.info(
                "chat: tools requested but %s is tool-incapable — "
                "swapping to openai", adapter.name,
            )
            adapter = self.adapters["openai"]

        tool_capable = (
            adapter.name in TOOL_CAPABLE_ADAPTERS and tool_registry is not None
        )
        tool_schema: list[dict] | None = None
        if tool_capable:
            tool_schema = (
                tool_registry.openai_schema()
                if adapter.name == "openai"
                else tool_registry.anthropic_schema()
            )

        logger.info(
            "chat: intent=%s adapter=%s model=%s tools=%s",
            intent.value, adapter.name, adapter.model, tool_capable,
        )

        last_result: CompletionResult | None = None
        tried_brains: set[str] = {adapter.name}  # tool-capable adapters tried this turn
        for _ in range(max_tool_iters + 1):
            try:
                result = adapter.complete(
                    msgs,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    system=system,
                    tools=tool_schema,
                )
            except Exception as e:
                self._log_failure_safe(user_id=user_id, adapter=adapter, error=str(e))
                # 1. FAIL OVER to another tool-capable brain — KEEP tools. The key
                #    resilience path: OpenAI 429 → retry this turn on Anthropic, so
                #    the tool layer keeps working when one cloud brain is down.
                alt = self._next_tool_brain(tried_brains) if tool_capable else None
                if alt is not None:
                    logger.warning(
                        "chat: tool-brain %s failed (%s) — failing over to %s",
                        adapter.name, e, alt.name,
                    )
                    tried_brains.add(alt.name)
                    adapter = alt
                    tool_schema = (
                        tool_registry.openai_schema()
                        if alt.name == "openai"
                        else tool_registry.anthropic_schema()
                    )
                    continue  # retry this turn on the new brain
                # 2. No tool-capable brain left → DEGRADE to a plain local answer
                #    (no tools) instead of erroring, so KAI stays responsive.
                local = self.adapters.get("ollama")
                if local is not None and local is not adapter:
                    logger.warning(
                        "chat: %s failed (%s) — degrading to a plain local "
                        "answer (no tools)", adapter.name, e,
                    )
                    try:
                        result = local.complete(
                            msgs, max_tokens=max_tokens,
                            temperature=temperature, system=system,
                        )
                    except Exception as e2:
                        self._log_failure_safe(user_id=user_id, adapter=local, error=str(e2))
                        raise
                    self.spend.log_result(user_id, result)
                    return result
                raise

            self.spend.log_result(user_id, result)
            last_result = result

            if not result.tool_calls or not tool_capable:
                return result

            msgs.append(
                {
                    "role": "assistant",
                    "content": result.content,
                    "tool_calls": [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": tc.name,
                                "arguments": json.dumps(tc.arguments),
                            },
                        }
                        for tc in result.tool_calls
                    ],
                }
            )

            for tc in result.tool_calls:
                tool_result = tool_registry.execute(tc.name, tc.arguments, tool_context)
                tool_result.call_id = tc.id
                # Auto-record tool failures so the next chat with a similar
                # prompt can warn the user. Silent — never break the chat
                # loop if the failure log itself fails to write.
                if tool_result.is_error:
                    try:
                        from app.services.failure_memory import record_failure
                        err_blob = tool_result.output if isinstance(
                            tool_result.output, dict
                        ) else {"error": str(tool_result.output)}
                        record_failure(
                            prompt=user_last,
                            detail=str(err_blob.get("error", "")) or "tool returned error",
                            category="tool_error",
                            tool_name=tc.name,
                            user_id=str(user_id),
                            context={
                                "arguments": _safe_args(tc.arguments),
                                "adapter": adapter.name,
                                "model": adapter.model,
                            },
                        )
                    except Exception as fm_err:
                        logger.warning(
                            "failure_memory: record_failure swallowed: %s", fm_err,
                        )
                msgs.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "name": tc.name,
                        "content": tool_result.as_content(),
                    }
                )

        raise ToolLoopExceededError(
            f"Tool loop exceeded {max_tool_iters} iterations; "
            f"last response had "
            f"{len(last_result.tool_calls) if last_result else 0} tool calls"
        )


def _safe_args(arguments) -> dict:
    """Strip secrets + truncate long values before logging tool arguments
    to the failure log. Mirrors the redaction the governance audit log does,
    so this can't accidentally land an API key in a grep-able file."""
    SECRET_KEY_PATTERNS = (
        "password", "secret", "token", "api_key", "apikey", "auth",
        "x-admin-token", "cookie", "bearer",
    )
    if not isinstance(arguments, dict):
        return {"_raw": str(arguments)[:200]}
    out = {}
    for k, v in arguments.items():
        if any(p in str(k).lower() for p in SECRET_KEY_PATTERNS):
            out[k] = "<redacted>"
            continue
        s = str(v)
        out[k] = s if len(s) <= 300 else s[:300] + f"… ({len(s)} chars)"
    return out
