"""Per-tenant seed data: documents (rendered to messy PDFs), mock system-of-record fixtures and eval cases.

Each tenant module is the single source of truth for all three, so PDFs, ERP/ITSM fixtures and the
eval ground truth can never drift apart.
"""

from scripts.tenant_data import acme_finops, meridian_health, nova_it_support
from scripts.tenant_data.common import DocSpec, TenantSeed

TENANT_SEEDS: dict[str, TenantSeed] = {
    acme_finops.TENANT_ID: acme_finops.seed(),
    nova_it_support.TENANT_ID: nova_it_support.seed(),
    meridian_health.TENANT_ID: meridian_health.seed(),
}

__all__ = ["TENANT_SEEDS", "DocSpec", "TenantSeed"]
