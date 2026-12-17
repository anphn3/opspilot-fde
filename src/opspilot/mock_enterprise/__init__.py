"""Mock enterprise systems (ERP, ITSM, Slack) with fault injection, served under `/mock/...`.

They behave like the legacy systems an FDE integrates with: the ERP does not deduplicate retried
writes unless explicitly configured to, writes can commit and then time out, and endpoints can be
told to fail transiently. Everything is driven by per-tenant JSON fixtures generated from the seed
data, so the eval ground truth and the systems of record never drift apart.
"""
