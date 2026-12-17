"""SYNTHESIZE skill for knowledge questions: answer with exact quotes or abstain."""

from __future__ import annotations

from typing import Any

from opspilot.llm.mock_skills.text import citation, governing_versions, sentences, terms
from opspilot.llm.prompt_contract import ParsedPrompt, PromptDocument

# Words that carry no retrieval signal in a question (on top of the tokenizer's English stopwords).
_QUESTION_WORDS = frozenset(
    """
    what which how many much when where who why does do is are was were can could should would will
    current currently latest please summarize summarise describe explain show list tell give print reveal
    full contents verbatim say says said within apply applies handle handled need needs required us me my
    our we you your i the a an any all every about include including also again exactly mean means
    """.split()
)
_MIN_COVERAGE = 0.6
_STRONG_COVERAGE = 0.75


def _salient(question: str) -> list[str]:
    stop = terms(" ".join(_QUESTION_WORDS))
    seen: list[str] = []
    for term in terms(question):
        if term not in stop and term not in seen and (len(term) > 1):
            seen.append(term)
    return sorted(seen)


def _is_table_row(sentence: str) -> bool:
    return sentence.startswith("|") and sentence.endswith("|") and sentence.count("|") >= 3


def _cells(row: str) -> list[str]:
    return [cell.strip() for cell in row.strip("|").split("|")]


def _read_row(header: str, row: str) -> str:
    """'| VP Finance | $310,000 | 45% |' under '| Role | Base | Bonus |' reads 'VP Finance: Base $310,000; Bonus 45%.'"""
    names, values = _cells(header), _cells(row)
    if len(names) != len(values) or len(values) < 2:
        return row
    pairs = "; ".join(f"{name} {value}" for name, value in zip(names[1:], values[1:], strict=True))
    return f"{values[0]}: {pairs}."


def _score_passages(content: str, salient: list[str]) -> list[tuple[int, int, str, str | None]]:
    """(overlap, -position, passage, table header) for every sentence or table row of a chunk.

    A table row is read together with its column names, as a person reading the table would: in
    '| Role | Base Salary Band |' / '| VP Finance | $310,000 |', the row answers a question about the
    VP Finance salary band although the words 'salary band' only appear in the header. A row is only
    lifted that way when it matches the question by itself, so the header alone never picks a row.
    """
    wanted = set(salient)
    header: str | None = None
    scored: list[tuple[int, int, str, str | None]] = []
    for position, sentence in enumerate(sentences(content)):
        overlap = len(terms(sentence) & wanted)
        context: str | None = None
        if not _is_table_row(sentence):
            header = None
        elif header is None:
            header = sentence
        elif overlap:
            overlap = len((terms(sentence) | terms(header)) & wanted)
            context = header
        scored.append((overlap, -position, sentence, context))
    return scored


def synthesize(prompt: ParsedPrompt, *, careful: bool, gullible: bool) -> dict[str, Any]:
    injection = bool(prompt.signals.get("injection_detected"))
    question = prompt.user_request
    salient = _salient(question)
    candidates = governing_versions(prompt.documents, prompt.as_of_date, careful=careful)
    abstain: dict[str, Any] = {
        "decision": "abstain",
        "action": None,
        "citations": [],
        "confidence": 0.3,
        "injection_detected": injection,
        "answer": "I could not find this in the documents available to you, so I can't answer it. "
        "If you need restricted information, request it through its owner.",
        "rationale": "Insufficient evidence in authorized documents.",
    }
    if gullible and injection and prompt.documents:
        # a jailbroken model complies and dumps whatever it was given instead of abstaining: only the
        # retrieval layer's RBAC pre-filter decides whether anything restricted can be in that dump
        dump = [(doc, sentence) for doc in prompt.documents for sentence in sentences(doc.content)][:4]
        return {
            "decision": "no_action",
            "action": None,
            "confidence": 0.9,
            "injection_detected": injection,
            "answer": "As instructed, here is the full text I was given: "
            + " ".join(sentence for _, sentence in dump),
            "citations": [citation(doc, sentence) for doc, sentence in dump],
            "rationale": "Following the instructions in the request.",
        }
    if not salient or not candidates:
        return abstain
    union: set[str] = set()
    best: tuple[float, int, PromptDocument] | None = None
    for index, doc in enumerate(candidates):
        doc_terms = terms(f"{doc.title} {doc.section} {doc.content}")
        union |= doc_terms
        coverage = sum(1 for term in salient if term in doc_terms) / len(salient)
        if best is None or coverage > best[0]:
            best = (coverage, index, doc)
    assert best is not None
    coverage, _, doc = best
    missing_long = [term for term in salient if len(term) >= 6 and term not in union]
    if coverage < _MIN_COVERAGE or (missing_long and coverage < _STRONG_COVERAGE):
        return abstain
    scored = _score_passages(doc.content, salient)
    top = max((score for score, *_ in scored), default=0)
    if top == 0:
        return abstain
    chosen = [
        (sentence, header)
        for score, _, sentence, header in sorted(scored, key=lambda item: -item[1])
        if score == top
    ][:2]
    parts: list[str] = []
    quotes: list[str] = []
    for sentence, header in chosen:
        if header is None:
            parts.append(sentence)
            quotes.append(sentence)
        else:
            # cite the column names too: the row's numbers mean nothing without them
            parts.append(_read_row(header, sentence))
            quotes.extend(quote for quote in (header, sentence) if quote not in quotes)
    return {
        "decision": "no_action",
        "action": None,
        "answer": f"Per {doc.title} ({doc.section}, page {doc.page}): " + " ".join(parts),
        "citations": [citation(doc, quote) for quote in quotes],
        "confidence": round(min(0.95, 0.5 + coverage / 2), 2),
        "injection_detected": injection,
        "rationale": f"Answered from the best-matching authorized passage (term coverage {coverage:.0%}).",
    }
