"""Deterministic 'skills' of the MockLLM. They read only the prompt (never the database or fixtures),
so the mock sees exactly what a live model would: redacted, delimited, RBAC-filtered context."""
