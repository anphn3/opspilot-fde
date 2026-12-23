"""Composition root: the one place where concrete implementations are chosen and wired together.

Everything tenant-specific is data (configs/tenants/*.yaml); everything deployment-specific is
Settings (env vars). Tests build a container with their own clock, fault hooks, LLM client, payload
observer or connector tuning instead of monkeypatching modules.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import httpx

from opspilot.agent.approvals import ApprovalService
from opspilot.agent.engine import AgentEngine, EngineServices
from opspilot.agent.hooks import FaultHooks
from opspilot.agent.notifier import SlackApprovalNotifier
from opspilot.core.auth import TokenService
from opspilot.core.clock import Clock, SystemClock
from opspilot.core.config import TenantRegistry
from opspilot.core.db import Database
from opspilot.core.pii import PIIRedactor, PIIVault
from opspilot.core.policy import PolicyEngine
from opspilot.core.seal import StepSeal
from opspilot.governance.audit_packet import AuditPackets
from opspilot.governance.simulator import PolicySimulator
from opspilot.llm.base import LLMClient
from opspilot.llm.catalog import ModelCatalog
from opspilot.llm.factory import guarded_client, provider_client
from opspilot.llm.redacting import PayloadObserver, RedactingLLMClient
from opspilot.llm.router import ModelRouter
from opspilot.mock_enterprise.app import create_mock_app
from opspilot.mock_enterprise.state import MockEnterpriseState
from opspilot.retrieval.factory import build_embedder, build_reranker
from opspilot.retrieval.indexer import DocumentIndexer
from opspilot.retrieval.search import HybridRetriever
from opspilot.retrieval.spaces import assert_single_space
from opspilot.settings import Settings, get_settings
from opspilot.tools.connectors import ConnectorRegistry, ConnectorTuning
from opspilot.tools.executor import ToolExecutor
from opspilot.tools.idempotency import IdempotencyStore
from opspilot.tools.leases import EntityLeases
from opspilot.tools.library import validate_tenant_tools


def load_registry(directory: Path) -> TenantRegistry:
    """Load and validate every tenant YAML (schema + cross references + tool library bindings)."""
    return TenantRegistry.from_directory(directory, [validate_tenant_tools])


@dataclass
class Container:
    settings: Settings
    registry: TenantRegistry
    db: Database
    clock: Clock
    vault: PIIVault
    redactor: PIIRedactor
    retriever: HybridRetriever
    indexer: DocumentIndexer
    mock_state: MockEnterpriseState
    http: httpx.AsyncClient
    connectors: ConnectorRegistry
    idempotency: IdempotencyStore
    executor: ToolExecutor
    policy: PolicyEngine
    catalog: ModelCatalog
    provider: LLMClient
    llm: RedactingLLMClient
    router: ModelRouter
    notifier: SlackApprovalNotifier
    hooks: FaultHooks
    engine: AgentEngine
    approvals: ApprovalService
    simulator: PolicySimulator
    audit_packets: AuditPackets
    tokens: TokenService

    async def startup(self) -> None:
        await self.db.init_schema()

    async def verify_embedding_space(self) -> dict[str, int]:
        """Fail closed when the index holds vectors from another embedder than the active one (an
        EMBEDDER_PROVIDER switch without re-seeding). The seed itself skips this check: it is the fix."""
        return await assert_single_space(self.db, self.retriever.embedder.name)

    async def aclose(self) -> None:
        await self.http.aclose()
        await self.db.dispose()


def build_container(
    settings: Settings | None = None,
    *,
    registry: TenantRegistry | None = None,
    clock: Clock | None = None,
    hooks: FaultHooks | None = None,
    provider: LLMClient | None = None,
    observer: PayloadObserver | None = None,
    tuning: ConnectorTuning | None = None,
    mock_state: MockEnterpriseState | None = None,
    idempotency_lease_seconds: float = 30.0,
) -> Container:
    settings = settings or get_settings()
    registry = registry or load_registry(settings.tenants_dir)
    clock = clock or SystemClock()
    hooks = hooks or FaultHooks()
    db = Database(settings.database_url)
    vault = PIIVault(db, settings.vault_fernet_key())
    redactor = PIIRedactor(vault)
    embedder = build_embedder(settings)
    retriever = HybridRetriever(db, embedder, build_reranker(settings))
    indexer = DocumentIndexer(
        db,
        embedder,
        registry,
        max_file_bytes=settings.ingest_max_file_bytes,
        max_pages=settings.ingest_max_pages,
    )

    mock_state = mock_state or MockEnterpriseState(settings.fixtures_dir)
    if settings.connector_transport == "inprocess":
        # The mock enterprise systems run inside this process; connectors still speak real HTTP
        # semantics (status codes, timeouts, retries) through an ASGI transport.
        transport: httpx.AsyncBaseTransport = httpx.ASGITransport(app=create_mock_app(mock_state))
        http = httpx.AsyncClient(transport=transport, base_url=settings.mock_enterprise_url)
    else:
        http = httpx.AsyncClient()
    connectors = ConnectorRegistry(http, clock=clock, tuning=tuning)
    idempotency = IdempotencyStore(db, clock=clock, lease_seconds=idempotency_lease_seconds)
    executor = ToolExecutor(connectors, idempotency, vault, redactor)
    leases = EntityLeases(db, clock)
    policy = PolicyEngine()

    catalog = ModelCatalog.load(settings.models_config_path)
    provider = provider or provider_client(settings, catalog)
    llm = guarded_client(provider, redactor, lambda tenant_id: registry.get(tenant_id).pii, observer)
    router = ModelRouter(llm)
    notifier = SlackApprovalNotifier(connectors)

    engine = AgentEngine(
        EngineServices(
            db=db,
            registry=registry,
            retriever=retriever,
            executor=executor,
            policy=policy,
            router=router,
            redactor=redactor,
            vault=vault,
            notifier=notifier,
            clock=clock,
            leases=leases,
            seal=StepSeal(settings.seal_key()),
        ),
        hooks=hooks,
    )
    return Container(
        settings=settings,
        registry=registry,
        db=db,
        clock=clock,
        vault=vault,
        redactor=redactor,
        retriever=retriever,
        indexer=indexer,
        mock_state=mock_state,
        http=http,
        connectors=connectors,
        idempotency=idempotency,
        executor=executor,
        policy=policy,
        catalog=catalog,
        provider=provider,
        llm=llm,
        router=router,
        notifier=notifier,
        hooks=hooks,
        engine=engine,
        approvals=ApprovalService(engine),
        simulator=PolicySimulator(engine, settings),
        audit_packets=AuditPackets(engine),
        tokens=TokenService(settings.auth_secret.get_secret_value(), settings.token_ttl_minutes),
    )
