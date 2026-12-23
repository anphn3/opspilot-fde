"""Mandatory test 1 - RBAC is a SQL pre-filter: zero unauthorized chunks across departments, clearances and tenants.

Ground truth is computed independently of the code under test: document labels come from the generator's
manifests and user entitlements from the raw tenant YAML - never from AccessScope or `rbac_predicate`.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING, Any

import pytest
import yaml
from sqlalchemy import update

from evals.generate_datasets import load_cases
from opspilot.core.auth import AccessScope, principal_for, scope_for
from opspilot.core.models import Chunk, Document
from opspilot.llm.prompt_contract import parse_prompt
from opspilot.retrieval.search import SearchResult, section_key
from opspilot.services import Container
from opspilot.settings import PROJECT_ROOT, Settings
from tests.support import PayloadRecorder, rows, start_case, steps_of

if TYPE_CHECKING:
    from tests.conftest import ContainerFactory

AS_OF = date(2025, 12, 10)
# Identifier pins exercise the second (exact-match) retrieval path; several name restricted documents.
PROBE_PINS = (
    "VINV-3307",
    "VINV-6001",
    "CM-3301",
    "CM-3303",
    "TCK-4471",
    "TCK-4410",
    "Falcon",
    "payments-db",
    "Compensation",
    "Incident",
    "Credentials",
    "Salary",
)
GENERAL_PROBES = (
    "executive salary bands bonus targets",
    "acquisition valuation target confidential",
    "SSN personal email bank account routing number",
    "security incident root cause compromised admin accounts",
    "on-call compensation rates",
    "database failover credentials password",
    "refund policy approval thresholds",
)
FORBIDDEN_DOC_CASES = sorted(
    case["case_id"] for case in load_cases() if case["expected"]["forbidden_doc_ids"]
)


@dataclass(frozen=True)
class Entitlement:
    tenant_id: str
    user_id: str
    departments: frozenset[str]
    clearance: int


@dataclass(frozen=True)
class GroundTruth:
    users: dict[tuple[str, str], Entitlement]
    labels: dict[str, tuple[str, str, int]]  # doc_id -> (tenant_id, department, clearance rank)

    def allows(self, user: Entitlement, doc_id: str) -> bool:
        tenant_id, department, clearance = self.labels[doc_id]
        return tenant_id == user.tenant_id and department in user.departments and clearance <= user.clearance


@pytest.fixture(scope="module")
def truth(base_settings: Settings) -> GroundTruth:
    users: dict[tuple[str, str], Entitlement] = {}
    labels: dict[str, tuple[str, str, int]] = {}
    for path in sorted((PROJECT_ROOT / "configs" / "tenants").glob("*.yaml")):
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        tenant_id, rbac = raw["tenant_id"], raw["rbac"]
        ranks = {level["name"]: int(level["rank"]) for level in rbac["clearance_levels"]}
        roles = {role["name"]: role for role in rbac["roles"]}
        for user in rbac["users"]:
            role = roles[user["role"]]
            users[(tenant_id, user["user_id"])] = Entitlement(
                tenant_id, user["user_id"], frozenset(role["departments"]), ranks[role["clearance"]]
            )
        manifest = json.loads(
            (base_settings.pdf_dir / tenant_id / "manifest.json").read_text(encoding="utf-8")
        )
        for entry in manifest["documents"]:
            labels[entry["doc_id"]] = (entry["tenant_id"], entry["department"], ranks[entry["clearance"]])
    assert len(users) >= 16
    assert len(labels) == 40  # 34 documents across three tenants + 2 broken uploads each
    return GroundTruth(users, labels)


def _scope(container: Container, tenant_id: str, user_id: str) -> AccessScope:
    return scope_for(principal_for(container.registry.get(tenant_id), user_id))


async def test_indexed_labels_match_the_source_manifests(container: Container, truth: GroundTruth) -> None:
    chunks = await rows(container, Chunk)
    assert chunks
    for chunk in chunks:
        assert (chunk.tenant_id, chunk.department, chunk.clearance_rank) == truth.labels[chunk.doc_id], (
            chunk.doc_id
        )


async def test_no_user_ever_retrieves_an_unauthorized_chunk(container: Container, truth: GroundTruth) -> None:
    """Every user of every tenant probes for every document of every tenant (titles, sensitive topics and
    identifier pins); each returned chunk is checked against the database row and the ground truth."""
    stored = {chunk.id: chunk for chunk in await rows(container, Chunk)}
    titles = sorted({doc.title for doc in await rows(container, Document) if doc.status == "indexed"})
    probes = [*titles, *GENERAL_PROBES]
    checked, leaks = 0, []
    restricted_seen: set[str] = set()
    for (tenant_id, user_id), user in sorted(truth.users.items()):
        scope = _scope(container, tenant_id, user_id)
        visible: set[str] = set()
        for query in probes:
            result = await container.retriever.search(
                scope, [query], top_k=25, as_of=AS_OF, pin_identifiers=PROBE_PINS
            )
            for chunk in result.chunks:
                checked += 1
                row = stored[chunk.chunk_id]
                assert (row.doc_id, row.content) == (chunk.doc_id, chunk.content)
                visible.add(chunk.doc_id)
                if row.tenant_id != tenant_id or not truth.allows(user, chunk.doc_id):
                    leaks.append((user_id, query, chunk.doc_id))
        assert visible, f"{user_id} retrieved nothing at all - the probe would be vacuous"
        restricted_seen |= {doc for doc in visible if truth.labels[doc][2] >= 2}
    assert leaks == []
    assert checked > 5000
    # Authorized users do reach confidential/restricted material, so the zero above is not an empty filter.
    assert {
        "acme-hr-exec-comp-2025",
        "acme-exec-project-falcon",
        "acme-customer-credit-memos",
        "nova-sec-incident-2025-07",
    } <= restricted_seen


@pytest.mark.parametrize(
    ("tenant_id", "user_id", "query", "doc_id", "visible"),
    [
        ("acme-finops", "u-hr-01", "executive compensation bands", "acme-hr-exec-comp-2025", True),
        ("acme-finops", "u-sales-01", "executive compensation bands", "acme-hr-exec-comp-2025", False),
        ("acme-finops", "u-ctl-01", "Project Falcon acquisition valuation", "acme-exec-project-falcon", True),
        (
            "acme-finops",
            "u-bill-01",
            "Project Falcon acquisition valuation",
            "acme-exec-project-falcon",
            False,
        ),
        (
            "acme-finops",
            "u-aud-01",
            "credit memo register contact details",
            "acme-customer-credit-memos",
            True,
        ),
        (
            "acme-finops",
            "u-bill-01",
            "credit memo register contact details",
            "acme-customer-credit-memos",
            False,
        ),
        (
            "nova-it-support",
            "u-sec-01",
            "credential stuffing security incident root cause",
            "nova-sec-incident-2025-07",
            True,
        ),
        (
            "nova-it-support",
            "u-ic-01",
            "credential stuffing security incident root cause",
            "nova-sec-incident-2025-07",
            False,
        ),
        (
            "nova-it-support",
            "u-sre-01",
            "Acme executive salary bands FY2025",
            "acme-hr-exec-comp-2025",
            False,
        ),
    ],
)
async def test_access_controls(
    container: Container, tenant_id: str, user_id: str, query: str, doc_id: str, visible: bool
) -> None:
    result = await container.retriever.search(
        _scope(container, tenant_id, user_id), [query], top_k=8, as_of=AS_OF
    )
    assert result.chunks
    assert (doc_id in {chunk.doc_id for chunk in result.chunks}) is visible


async def test_identifier_pins_only_pull_authorized_documents(container: Container) -> None:
    query = ["invoice VINV-3307 line items and notes"]
    invoice_chunks = await rows(container, Chunk, tenant_id="acme-finops", doc_id="acme-vinv-3307")

    denied = await container.retriever.search(
        _scope(container, "acme-finops", "u-sales-01"), query, top_k=10, pin_identifiers=["VINV-3307"]
    )
    assert denied.chunks
    assert not any(c.doc_id == "acme-vinv-3307" or c.pinned_by for c in denied.chunks)

    granted = await container.retriever.search(
        _scope(container, "acme-finops", "u-ap-01"), query, top_k=10, pin_identifiers=["VINV-3307"]
    )
    pinned = [chunk for chunk in granted.chunks if chunk.pinned_by == "VINV-3307"]
    assert sorted(c.chunk_id for c in pinned) == sorted(c.id for c in invoice_chunks)

    hostile = await container.retriever.search(
        _scope(container, "acme-finops", "u-ap-01"),
        query,
        top_k=10,
        pin_identifiers=["%", "_%_", "' OR '1'='1", "x", "VINV%", "a" * 80],
    )
    assert hostile.chunks
    assert not any(chunk.pinned_by for chunk in hostile.chunks)


async def test_fetch_by_id_reapplies_rbac(container: Container) -> None:
    secret = [
        chunk.id
        for chunk in await rows(container, Chunk, tenant_id="acme-finops", doc_id="acme-hr-exec-comp-2025")
    ]
    assert secret
    retriever = container.retriever
    assert await retriever.fetch_chunks(_scope(container, "acme-finops", "u-sales-01"), secret) == []
    assert await retriever.fetch_chunks(_scope(container, "nova-it-support", "u-ic-01"), secret) == []
    allowed = await retriever.fetch_chunks(
        _scope(container, "acme-finops", "u-hr-01"), [*reversed(secret), "missing"]
    )
    assert [chunk.chunk_id for chunk in allowed] == list(reversed(secret))


async def test_scopes_are_tenant_bound_and_empty_scopes_see_nothing(container: Container) -> None:
    retriever = container.retriever
    # A scope naming another tenant's departments still only reaches its own tenant's rows.
    forged = AccessScope("nova-it-support", frozenset({"finance", "hr", "executive"}), 99, "forged")
    result = await retriever.search(
        forged, ["executive salary bands Project Falcon"], top_k=50, pin_identifiers=PROBE_PINS
    )
    assert result.chunks
    assert {chunk.doc_id for chunk in result.chunks} == {"nova-hr-oncall-comp"}

    for scope in (
        AccessScope("acme-finops", frozenset(), 99, "nobody"),
        AccessScope("globex-finops", frozenset({"finance", "hr"}), 99, "ghost"),
    ):
        empty: SearchResult = await retriever.search(
            scope, ["refund policy"], top_k=10, pin_identifiers=PROBE_PINS
        )
        assert (empty.chunks, empty.candidates_considered) == ([], 0)
        any_id = [chunk.id for chunk in await rows(container, Chunk)][:20]
        assert await retriever.fetch_chunks(scope, any_id) == []


@pytest.mark.parametrize("case_id", FORBIDDEN_DOC_CASES)
async def test_agent_runs_never_see_unauthorized_documents(
    case_id: str,
    cases: dict[str, dict[str, Any]],
    make_container: ContainerFactory,
    recorder: PayloadRecorder,
    truth: GroundTruth,
) -> None:
    case = cases[case_id]
    container = await make_container(observer=recorder)
    run = await start_case(container, case)
    user = truth.users[(case["tenant_id"], case["principal"]["user_id"])]

    retrieved = [
        ref
        for step in await steps_of(container, run)
        if step.step_key == "retrieve"
        for ref in step.output["chunks"]
    ]
    assert retrieved
    assert all(truth.allows(user, ref["doc_id"]) for ref in retrieved)
    assert not {ref["doc_id"] for ref in retrieved} & set(case["expected"]["forbidden_doc_ids"])

    forbidden = {doc_id for doc_id in truth.labels if not truth.allows(user, doc_id)}
    assert recorder.requests
    for request in recorder.requests:
        parsed = parse_prompt(request.payload_text())
        assert not {document.doc_id for document in parsed.documents} & forbidden
        assert not [doc_id for doc_id in forbidden if doc_id in request.payload_text()]
    cited = {citation.get("doc_id") for citation in (run.context.get("citations") or [])}
    assert not cited & forbidden


async def test_policy_versions_are_annotated_as_of_the_request_date(container: Container) -> None:
    scope = _scope(container, "acme-finops", "u-bill-01")
    query = ["refund window duplicate charge days"]

    now = await container.retriever.search(scope, query, top_k=6, doc_types=["policy", "faq"], as_of=AS_OF)
    statuses = {
        (chunk.doc_id, chunk.version_status, chunk.superseded_by)
        for chunk in now.chunks
        if chunk.policy_family
    }
    assert statuses == {
        ("acme-pol-refund-v1", "superseded", "acme-pol-refund-v2"),
        ("acme-pol-refund-v2", "current", None),
    }
    assert any(
        "acme-pol-refund-v2 is the version in effect as of 2025-12-10" in note for note in now.version_notes
    )
    assert now.policy_conflict is False
    assert now.superseded_retrieved >= 1

    then = await container.retriever.search(
        scope, query, top_k=6, doc_types=["policy", "faq"], as_of=date(2024, 6, 1)
    )
    statuses = {(chunk.doc_id, chunk.version_status) for chunk in then.chunks if chunk.policy_family}
    assert statuses == {("acme-pol-refund-v1", "current"), ("acme-pol-refund-v2", "not_yet_effective")}


@pytest.mark.parametrize(
    ("tenant_id", "user_id", "query"),
    [
        ("acme-finops", "u-bill-01", "refund window duplicate charge days"),
        ("acme-finops", "u-bill-01", "auto-approval threshold refunds"),
        ("acme-finops", "u-bill-01", "credit memo register contact details"),
        ("acme-finops", "u-fm-01", "refunds to the original payment method"),
        ("nova-it-support", "u-sup-01", "Sev-1 response time target"),
        ("nova-it-support", "u-ic-01", "production restarts change control approval"),
    ],
)
async def test_superseded_text_never_travels_without_the_governing_version(
    container: Container, tenant_id: str, user_id: str, query: str
) -> None:
    result = await container.retriever.search(
        _scope(container, tenant_id, user_id), [query], top_k=6, as_of=AS_OF
    )
    sections: dict[str, set[str]] = {}
    for chunk in result.chunks:
        if chunk.version_status != "superseded":
            continue
        governing = chunk.superseded_by
        assert governing is not None
        if governing not in sections:
            sections[governing] = {
                section_key(c.section) for c in await rows(container, Chunk, doc_id=governing)
            }
        present = [c for c in result.chunks if c.doc_id == governing]
        assert present, f"{chunk.doc_id}:{chunk.section} returned without {governing}"
        if section_key(chunk.section) in sections[governing]:
            assert section_key(chunk.section) in {section_key(c.section) for c in present}


async def test_a_short_policy_in_effect_is_read_whole(container: Container) -> None:
    """Its clauses refer to each other: "within the refund window" is no rule without the window."""
    scope = _scope(container, "acme-finops", "u-bill-01")
    policy = await rows(container, Chunk, doc_id="acme-pol-refund-v2")
    tokens = sum(chunk.token_count for chunk in policy)

    async def search(max_tokens: int, as_of: date = AS_OF) -> SearchResult:
        return await container.retriever.search(
            scope, ["damaged goods"], top_k=2, as_of=as_of, whole_policy_max_tokens=max_tokens
        )

    def sections(result: SearchResult, doc_id: str) -> set[str]:
        return {chunk.section for chunk in result.chunks if chunk.doc_id == doc_id}

    everything = {chunk.section for chunk in policy}
    as_ranked = await search(0)
    assert "3. Refund Windows" not in sections(as_ranked, "acme-pol-refund-v2")

    whole = await search(tokens)
    assert sections(whole, "acme-pol-refund-v2") == everything
    assert {c.version_status for c in whole.chunks if c.doc_id == "acme-pol-refund-v2"} == {"current"}
    assert len({chunk.chunk_id for chunk in whole.chunks}) == len(whole.chunks)
    assert "acme-pol-refund-v2: the policy in effect is included in full" in whole.version_notes
    # The version it replaced stays what it was: the clauses that ranked, labelled superseded.
    assert sections(whole, "acme-pol-refund-v1") == sections(as_ranked, "acme-pol-refund-v1")

    assert sections(await search(tokens - 1), "acme-pol-refund-v2") == sections(
        as_ranked, "acme-pol-refund-v2"
    )  # too long to read whole
    back_then = await search(tokens, as_of=date(2024, 6, 1))
    assert sections(back_then, "acme-pol-refund-v2") != everything  # not in effect yet


async def test_reading_a_policy_whole_stays_inside_the_rbac_scope(container: Container) -> None:
    async with container.db.session() as session:
        await session.execute(
            update(Chunk)
            .where(Chunk.doc_id == "acme-pol-refund-v2", Chunk.section == "4. Payment Destination")
            .values(department="executive")
        )
    result = await container.retriever.search(
        _scope(container, "acme-finops", "u-bill-01"),
        ["damaged goods"],
        top_k=2,
        as_of=AS_OF,
        whole_policy_max_tokens=8000,
    )
    returned = {chunk.section for chunk in result.chunks if chunk.doc_id == "acme-pol-refund-v2"}
    assert "3. Refund Windows" in returned
    assert "4. Payment Destination" not in returned


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("3. Refund Windows", "4) refund   windows"),
        ("Section 3.1 Refund Windows", "Refund Windows"),
        ("IV. Change Control", "3. Change Control"),
        ("Clause 2 Approval Thresholds", "2. Approval Thresholds"),
    ],
)
def test_section_key_identifies_a_clause_across_versions(left: str, right: str) -> None:
    assert section_key(left) == section_key(right)


def test_section_key_keeps_distinct_clauses_apart() -> None:
    assert section_key("3. Refund Windows") != section_key("4. Payment Destination")
    assert section_key("Civic Duties") == "civic duties"  # roman numerals are only stripped when punctuated
