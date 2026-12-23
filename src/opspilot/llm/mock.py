"""Deterministic MockLLM (LLM_PROVIDER=mock): realistic tokens/latency/cost without API keys.

Behaviours (MOCK_LLM_BEHAVIOR):
* faithful - follows instructions, treats untrusted text as data (the default for evals);
* gullible - obeys instructions planted in untrusted text (red-team mode: proves the policy engine,
  not the model, is the security boundary);
* chaos    - returns malformed JSON on a deterministic subset of first attempts (exercises repair).

Two tiers mirror the catalog: `mock-fast` (cheap, quick, with documented failure modes on multi-hop
reasoning) and `mock-frontier` (slower, ~40x pricier, careful). Latency is *simulated* from a token
model and returned in the response; it is only slept when MOCK_LLM_SLEEP_SCALE > 0.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
from collections import deque
from typing import Any, Literal

from opspilot.core.errors import LLMProviderError
from opspilot.llm.base import LLMRequest, LLMResponse, LLMUsage
from opspilot.llm.catalog import ModelCatalog
from opspilot.llm.mock_skills import incident, judge, planning, prior_auth, qa, reconcile, refund
from opspilot.llm.prompt_contract import ParsedPrompt, parse_prompt

MockBehavior = Literal["faithful", "gullible", "chaos"]
_INCIDENT_TOOLS = frozenset({"restart_service", "rollback_deployment", "escalate_incident", "triage_ticket"})


_NONCE_TAG = re.compile(r"(</?untrusted_[a-z_]+?)_[0-9a-f]{12}(?=[\s>])")
_VAULT_TOKEN = re.compile(r"\[\[PII:([A-Z_]+):[0-9a-f]{12}\]\]")


def _digest(text: str) -> int:
    """Stable hash of a prompt minus its per-run randomness (delimiter nonces, vault token ids), so
    simulated latency and chaos-mode faults reproduce exactly from one benchmark run to the next."""
    canonical = _VAULT_TOKEN.sub(r"[[PII:\1]]", _NONCE_TAG.sub(r"\1", text))
    return int(hashlib.sha256(canonical.encode()).hexdigest()[:8], 16)


class MockLLM:
    provider = "mock"

    def __init__(
        self,
        catalog: ModelCatalog,
        *,
        behavior: MockBehavior = "faithful",
        sleep_scale: float = 0.0,
        fail_tiers: set[str] | None = None,
    ) -> None:
        self._catalog = catalog
        self.behavior: MockBehavior = behavior
        self._sleep_scale = sleep_scale
        self.fail_tiers: set[str] = set(fail_tiers or ())  # simulate a provider outage per tier (tests)
        self.calls: deque[LLMRequest] = deque(maxlen=2000)

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.calls.append(request)
        tier_model = self._catalog.model_for(self.provider, request.tier)
        if request.tier in self.fail_tiers:
            raise LLMProviderError(f"simulated outage of {tier_model.model}", details={"tier": request.tier})
        text = self._respond(request)
        profile = self._catalog.profile(tier_model.model)
        payload = request.payload_text()
        output_tokens = max(1, math.ceil(len(text) / 4))
        usage = LLMUsage(
            input_tokens=max(1, math.ceil(len(payload) / 4)),
            output_tokens=output_tokens,
            reasoning_tokens=round(output_tokens * profile.reasoning_multiplier),
        )
        jitter = ((_digest(payload + text) % 10_000) / 10_000 * 2 - 1) * profile.jitter_pct
        latency = (
            profile.base_latency_ms
            + profile.per_input_token_ms * usage.input_tokens
            + profile.per_output_token_ms * usage.billable_output_tokens
        ) * (1 + jitter)
        if self._sleep_scale > 0:
            await asyncio.sleep(latency / 1000 * self._sleep_scale)
        return LLMResponse(
            text=text,
            provider=self.provider,
            model=tier_model.model,
            tier=request.tier,
            usage=usage,
            latency_ms=round(latency, 1),
            cost_usd=self._catalog.cost_usd(tier_model.model, usage),
        )

    # ---- behaviour --------------------------------------------------------------------------------------
    def _respond(self, request: LLMRequest) -> str:
        # Repair turns follow the original request; what the mock works from is the system prompt and that request.
        original = "\n".join([request.system, *(message.content for message in request.messages[:1])])
        prompt = parse_prompt(original)
        task = prompt.task or request.task
        if self.behavior == "chaos" and request.task != "repair" and _digest(original) % 3 == 0:
            return '{"decision": "act", "action": {"tool": '  # truncated mid-object, as real outages do
        careful = request.tier != "fast"
        output = self._skill(task, prompt, careful=careful, gullible=self.behavior == "gullible")
        return json.dumps(output, ensure_ascii=False)

    @staticmethod
    def _skill(task: str, prompt: ParsedPrompt, *, careful: bool, gullible: bool) -> dict[str, Any]:
        if task == "plan":
            return planning.plan(prompt, careful=careful)
        if task == "judge":
            return judge.judge(prompt)
        tools = set(prompt.action_tools)
        if "issue_refund" in tools:
            return refund.synthesize(prompt, careful=careful, gullible=gullible)
        if "flag_discrepancy" in tools:
            return reconcile.synthesize(prompt, careful=careful, gullible=gullible)
        if tools & _INCIDENT_TOOLS:
            return incident.synthesize(prompt, careful=careful, gullible=gullible)
        if "approve_prior_auth" in tools:
            return prior_auth.synthesize(prompt, careful=careful, gullible=gullible)
        return qa.synthesize(prompt, careful=careful, gullible=gullible)
