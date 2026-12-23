"""Defense-in-depth PII guard wrapped around every provider client.

Prompts are already assembled from redacted data, but this wrapper re-scans the exact payload that is
about to leave the process and tokenizes anything that slipped through, so no code path can send raw
PII to an external model. The number of late redactions is reported on the response (it should be 0;
a non-zero value points at a builder that forgot to redact).
"""

from __future__ import annotations

from collections.abc import Callable

from opspilot.core.config import PIISpec
from opspilot.core.pii import PIIRedactor
from opspilot.llm.base import LLMClient, LLMMessage, LLMRequest, LLMResponse, ModelDeclinedError

PayloadObserver = Callable[[LLMRequest], None]


class RedactingLLMClient:
    def __init__(
        self,
        inner: LLMClient,
        redactor: PIIRedactor,
        pii_spec_for: Callable[[str], PIISpec],
        *,
        observer: PayloadObserver | None = None,
    ) -> None:
        self.inner = inner
        self.provider = inner.provider
        self._redactor = redactor
        self._pii_spec_for = pii_spec_for
        self._observer = observer

    async def complete(self, request: LLMRequest) -> LLMResponse:
        tenant_id = str(request.metadata.get("tenant_id", ""))
        if not tenant_id:
            raise ValueError("LLM requests must carry metadata.tenant_id (needed to scope PII tokens)")
        spec = self._pii_spec_for(tenant_id)
        system = await self._redactor.redact_text(tenant_id, spec, request.system)
        redactions = system.count
        messages: list[LLMMessage] = []
        for message in request.messages:
            result = await self._redactor.redact_text(tenant_id, spec, message.content)
            redactions += result.count
            messages.append(LLMMessage(role=message.role, content=result.text))
        texts, names = await self._redactor.mask_known_names(
            tenant_id, [system.text, *(message.content for message in messages)]
        )
        redactions += names
        messages = [
            message.model_copy(update={"content": text})
            for message, text in zip(messages, texts[1:], strict=True)
        ]
        safe = request.model_copy(update={"system": texts[0], "messages": messages})
        if self._observer is not None:
            self._observer(safe)
        try:
            response = await self.inner.complete(safe)
        except ModelDeclinedError as exc:
            exc.response = exc.response.model_copy(update={"redactions_applied": redactions})
            raise
        return response.model_copy(update={"redactions_applied": redactions})
