"""Permission-aware hybrid retrieval: layout-aware PDF ingestion, BM25 + dense search fused with RRF.

Authorization is enforced in the SQL `WHERE` clause of every candidate query (see `search.py`); no
code path loads chunks outside the caller's `AccessScope` and filters them afterwards.
"""
