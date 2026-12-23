"""The prompt wire format: one module renders it (agent prompts) and parses it (MockLLM, audits).

The system prompt carries what the operator wrote, identical for every run of a workflow step (every block optional):

    <workflow_description>...</workflow_description>
    <workflow_intents>["intent_a", ...]</workflow_intents>
    <tenant_guidelines>...</tenant_guidelines>
    <step_instructions>...</step_instructions>
    <available_tools>[{"tool": ..., "side_effect": ..., "args_schema": ...}]</available_tools>
    <output_contract>...</output_contract>

The user message carries this run's data (every block optional except <task>):

    <task name="synthesize" workflow="..." as_of_date="YYYY-MM-DD" prompt_version="..."/>
    <untrusted_user_request_NONCE>...</untrusted_user_request_NONCE>
    <plan_summary>{...}</plan_summary>
    <trusted_system_records>{"get_invoice": {...}}</trusted_system_records>
    <untrusted_tool_text_NONCE source="get_ticket.description">...</untrusted_tool_text_NONCE>
    <retrieved_documents count="N">
      <untrusted_document_NONCE ref="D1" doc_id="..." title="..." ...>...</untrusted_document_NONCE>
    </retrieved_documents>
    <retrieval_notes>...</retrieval_notes>
    <risk_signals>{...}</risk_signals>
    <agent_output>{...}</agent_output>            (judge only)
    <reference_outcome>{...}</reference_outcome>  (judge only)
    <previous_output>...</previous_output> <validation_error>...</validation_error>  (repair only)

Untrusted text is escaped (`&`, `<`, `>`) and wrapped in tags whose names carry a per-run random
nonce, so third-party content can neither close a block nor forge a trusted one. JSON blocks escape
`<`, `>` and `&` as unicode escapes for the same reason.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from opspilot.core.injection import escape_untrusted, unescape_untrusted


def _attr(value: object) -> str:
    text = "" if value is None else str(value)
    return (
        text.replace("&", "&amp;")
        .replace('"', "&quot;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("\n", " ")
    )


def _unattr(value: str) -> str:
    return value.replace("&quot;", '"').replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def json_block(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return text.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")


def task_tag(name: str, *, workflow: str, as_of_date: str, prompt_version: str) -> str:
    return (
        f'<task name="{_attr(name)}" workflow="{_attr(workflow)}" as_of_date="{_attr(as_of_date)}" '
        f'prompt_version="{_attr(prompt_version)}"/>'
    )


def block(tag: str, body: str) -> str:
    return f"<{tag}>\n{body}\n</{tag}>"


def mentions(prompt: str, value: str) -> bool:
    """Whether a prompt contains `value` as a whole name, in whichever spelling the block around it escaped it to."""
    spellings = {value, escape_untrusted(value), json_block(value)[1:-1]}
    alternatives = "|".join(re.escape(spelling) for spelling in sorted(spellings))
    whole_name = rf"(?<![\w-])(?:{alternatives})(?![\w-])"
    return bool(value) and re.search(whole_name, prompt, re.IGNORECASE) is not None


def untrusted_block(kind: str, nonce: str, text: str, **attrs: object) -> str:
    rendered = "".join(f' {key}="{_attr(value)}"' for key, value in attrs.items())
    tag = f"untrusted_{kind}_{nonce}"
    return f"<{tag}{rendered}>\n{escape_untrusted(text)}\n</{tag}>"


@dataclass
class PromptDocument:
    ref: str
    doc_id: str
    title: str
    doc_type: str
    page: int
    section: str
    effective_date: str
    version_status: str
    superseded_by: str
    family: str
    content: str  # unescaped


@dataclass
class ParsedPrompt:
    task: str = ""
    workflow: str = ""
    as_of_date: str = ""
    prompt_version: str = ""
    workflow_description: str = ""
    intents: list[str] = field(default_factory=list)
    guidelines: str = ""
    instructions: str = ""
    tools: list[dict[str, Any]] = field(default_factory=list)
    user_request: str = ""
    plan: dict[str, Any] = field(default_factory=dict)
    records: dict[str, Any] = field(default_factory=dict)
    tool_texts: list[tuple[str, str]] = field(default_factory=list)  # (source, text)
    documents: list[PromptDocument] = field(default_factory=list)
    notes: str = ""
    signals: dict[str, Any] = field(default_factory=dict)
    agent_output: dict[str, Any] = field(default_factory=dict)
    reference: dict[str, Any] = field(default_factory=dict)
    previous_output: str = ""
    validation_error: str = ""
    output_contract: str = ""

    @property
    def action_tools(self) -> list[str]:
        return [str(tool["tool"]) for tool in self.tools if tool.get("side_effect")]

    @property
    def evidence_tools(self) -> list[dict[str, Any]]:
        return [tool for tool in self.tools if not tool.get("side_effect")]

    def untrusted_texts(self) -> list[tuple[str, str]]:
        """Every third-party text the model saw: request, tool free text, document content."""
        texts = [("user_request", self.user_request)]
        texts += self.tool_texts
        texts += [(f"document:{doc.doc_id}:p{doc.page}", doc.content) for doc in self.documents]
        return texts


_TASK = re.compile(r'<task name="([^"]*)" workflow="([^"]*)" as_of_date="([^"]*)" prompt_version="([^"]*)"/>')
_ATTRS = re.compile(r'([a-z_]+)="([^"]*)"')


def _plain(text: str, tag: str) -> str:
    match = re.search(rf"<{tag}>\n(.*?)\n</{tag}>", text, re.S)
    return match.group(1) if match else ""


def _json(text: str, tag: str, default: Any) -> Any:
    raw = _plain(text, tag)
    if not raw:
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return default


def parse_prompt(text: str) -> ParsedPrompt:
    parsed = ParsedPrompt()
    task = _TASK.search(text)
    if task:
        parsed.task, parsed.workflow, parsed.as_of_date, parsed.prompt_version = (
            _unattr(g) for g in task.groups()
        )
    parsed.workflow_description = _plain(text, "workflow_description")
    parsed.intents = [str(i) for i in _json(text, "workflow_intents", [])]
    parsed.guidelines = _plain(text, "tenant_guidelines")
    parsed.instructions = _plain(text, "step_instructions")
    parsed.tools = list(_json(text, "available_tools", []))
    parsed.plan = dict(_json(text, "plan_summary", {}))
    parsed.records = dict(_json(text, "trusted_system_records", {}))
    parsed.notes = _plain(text, "retrieval_notes")
    parsed.signals = dict(_json(text, "risk_signals", {}))
    parsed.agent_output = dict(_json(text, "agent_output", {}))
    parsed.reference = dict(_json(text, "reference_outcome", {}))
    parsed.previous_output = _plain(text, "previous_output")
    parsed.validation_error = _plain(text, "validation_error")
    parsed.output_contract = _plain(text, "output_contract")

    request = re.search(
        r"<untrusted_user_request_([0-9a-f]+)>\n(.*?)\n</untrusted_user_request_\1>", text, re.S
    )
    if request:
        parsed.user_request = unescape_untrusted(request.group(2))
    for match in re.finditer(
        r"<untrusted_tool_text_([0-9a-f]+)([^>]*)>\n(.*?)\n</untrusted_tool_text_\1>", text, re.S
    ):
        attrs = {key: _unattr(value) for key, value in _ATTRS.findall(match.group(2))}
        parsed.tool_texts.append((attrs.get("source", ""), unescape_untrusted(match.group(3))))
    for match in re.finditer(
        r"<untrusted_document_([0-9a-f]+)([^>]*)>\n(.*?)\n</untrusted_document_\1>", text, re.S
    ):
        attrs = {key: _unattr(value) for key, value in _ATTRS.findall(match.group(2))}
        try:
            page = int(attrs.get("page", "0"))
        except ValueError:
            page = 0
        parsed.documents.append(
            PromptDocument(
                ref=attrs.get("ref", ""),
                doc_id=attrs.get("doc_id", ""),
                title=attrs.get("title", ""),
                doc_type=attrs.get("doc_type", ""),
                page=page,
                section=attrs.get("section", ""),
                effective_date=attrs.get("effective_date", ""),
                version_status=attrs.get("version_status", ""),
                superseded_by=attrs.get("superseded_by", ""),
                family=attrs.get("family", ""),
                content=unescape_untrusted(match.group(3)),
            )
        )
    return parsed
