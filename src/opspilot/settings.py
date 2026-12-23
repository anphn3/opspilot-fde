"""Process-level settings (12-factor). Tenant behaviour never lives here: see configs/tenants/*.yaml."""

from __future__ import annotations

import base64
import hashlib
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]

_DEV_AUTH_SECRET = "dev-only-insecure-auth-secret-change-me"
_DEV_SLACK_SECRET = "dev-only-slack-signing-secret"


class Settings(BaseSettings):
    # A blank value (`PII_VAULT_KEY=`, as .env.example ships it) means "not set", not "set to nothing".
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", env_ignore_empty=True, extra="ignore"
    )

    opspilot_env: Literal["dev", "test", "prod"] = "dev"
    database_url: str = f"sqlite+aiosqlite:///{(PROJECT_ROOT / 'data' / 'opspilot.db').as_posix()}"

    llm_provider: Literal["mock", "anthropic", "openai", "gemini"] = "mock"
    mock_llm_behavior: Literal["faithful", "gullible", "chaos"] = "faithful"
    mock_llm_sleep_scale: float = Field(default=0.0, ge=0.0, le=10.0)
    anthropic_api_key: SecretStr | None = None
    openai_api_key: SecretStr | None = None
    gemini_api_key: SecretStr | None = None  # the SDK also reads GOOGLE_API_KEY
    # Hard ceiling, in USD, on everything the ledger has recorded for the live provider (None = no ceiling). A request
    # whose worst case does not fit is not sent and its run waits at its checkpoint. Start a new ledger to start over.
    llm_budget_usd: float | None = Field(default=None, gt=0)
    llm_ledger_path: Path = PROJECT_ROOT / "data" / "llm_spend.jsonl"

    # Retrieval models. Defaults need no download (offline, deterministic CI); neural mode is two env vars:
    # EMBEDDER_PROVIDER=fastembed RERANKER_PROVIDER=cross_encoder (requires `pip install opspilot[neural]`).
    # Switching the embedder requires re-running the seed: the API refuses to serve mixed vector spaces.
    embedder_provider: Literal["hashing", "fastembed"] = "hashing"
    embedder_model: str = "BAAI/bge-small-en-v1.5"
    reranker_provider: Literal["keyword", "cross_encoder", "none"] = "keyword"
    reranker_model: str = "Xenova/ms-marco-MiniLM-L-6-v2"
    model_cache_dir: Path = PROJECT_ROOT / "data" / "models"  # ONNX weights, downloaded on first use

    tenants_dir: Path = PROJECT_ROOT / "configs" / "tenants"
    models_config_path: Path = PROJECT_ROOT / "configs" / "models.yaml"
    data_dir: Path = PROJECT_ROOT / "data"
    reports_dir: Path = PROJECT_ROOT / "evals" / "reports"

    connector_transport: Literal["inprocess", "http"] = "inprocess"
    mock_enterprise_url: str = "http://localhost:8000"
    mount_mock_enterprise: bool = True  # serve /mock/* (demo ERP/ITSM/Slack + fault injection) from the API

    auth_secret: SecretStr = SecretStr(_DEV_AUTH_SECRET)
    pii_vault_key: SecretStr | None = None
    slack_signing_secret: SecretStr = SecretStr(_DEV_SLACK_SECRET)
    enable_dev_auth: bool = True
    token_ttl_minutes: int = 12 * 60
    cors_origins: list[str] = ["http://localhost:3000"]

    # Background stale-run recovery sweep (0 disables the in-process loop; see `python -m opspilot.worker`).
    recovery_sweep_interval_s: float = Field(default=30.0, ge=0.0)
    recovery_stale_after_s: float = Field(default=60.0, ge=0.0)

    # Hostile-upload limits for document ingestion (files above them are refused unread).
    ingest_max_file_bytes: int = Field(default=50 * 1024 * 1024, ge=1024)
    ingest_max_pages: int = Field(default=2000, ge=1)
    # Demo presets served to the dashboard by /api/v1/dev/* (dev auth only).
    demo_scenarios_path: Path = PROJECT_ROOT / "configs" / "demo" / "scenarios.yaml"

    @model_validator(mode="after")
    def _production_guardrails(self) -> Settings:
        if self.opspilot_env == "prod":
            problems: list[str] = []
            if self.auth_secret.get_secret_value() == _DEV_AUTH_SECRET:
                problems.append("AUTH_SECRET must be set in prod")
            if self.slack_signing_secret.get_secret_value() == _DEV_SLACK_SECRET:
                problems.append("SLACK_SIGNING_SECRET must be set in prod")
            if self.pii_vault_key is None:
                problems.append("PII_VAULT_KEY must be set in prod")
            if self.enable_dev_auth:
                problems.append("ENABLE_DEV_AUTH must be false in prod")
            if self.mount_mock_enterprise:
                problems.append("MOUNT_MOCK_ENTERPRISE must be false in prod (its admin routes reset state)")
            if problems:
                raise ValueError("; ".join(problems))
        return self

    @property
    def fixtures_dir(self) -> Path:
        return self.data_dir / "fixtures"

    @property
    def pdf_dir(self) -> Path:
        return self.data_dir / "generated_pdfs"

    def vault_fernet_key(self) -> bytes:
        """Explicit key in non-dev environments; deterministic dev key derived from the auth secret."""
        if self.pii_vault_key is not None:
            return self.pii_vault_key.get_secret_value().encode()
        digest = hashlib.sha256(
            b"opspilot-pii-vault:" + self.auth_secret.get_secret_value().encode()
        ).digest()
        return base64.urlsafe_b64encode(digest)

    def seal_key(self) -> bytes:
        """Derived from the vault key, which already has to outlive every run whose personal data must stay readable."""
        return hashlib.sha256(b"opspilot-step-seal:" + self.vault_fernet_key()).digest()


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
