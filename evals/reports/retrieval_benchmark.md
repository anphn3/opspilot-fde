# Retrieval Benchmark: Paraphrased & Semantic Queries

Generated 2026-12-19 17:36 UTC - dataset `retrieval_semantic.jsonl` - 36 cases (30 answerable + 6 RBAC probes) - top-5 (at most 3 per document) - gate: **PASS**

Measured on CPU: Python 3.12.10, Windows-11, AMD64 Family 25 Model 116 Stepping 1, AuthenticAMD; fastembed 0.10.0, onnxruntime 1.32.0. Backend: sqlite-python (Okapi BM25 + cosine in Python). Latency = median of 3 runs per query, after warm-up.

| Arm | Recall@1 | Recall@5 | MRR@5 | NDCG@5 | RBAC leak | p50 ms | p95 ms |
|---|---:|---:|---:|---:|---:|---:|---:|
| `bm25_only` | 56.7% | 66.7% | 0.598 | 0.481 | 0.0% | 4.1 | 8.5 |
| `hashing_rrf_keyword` | 50.0% | 70.0% | 0.569 | 0.467 | 0.0% | 6.5 | 13.4 |
| `neural_dense_only` | 76.7% | 86.7% | 0.817 | 0.713 | 0.0% | 14.3 | 22.8 |
| `neural_hybrid_rrf` | 66.7% | 90.0% | 0.758 | 0.642 | 0.0% | 15.5 | 25.3 |
| `neural_hybrid_cross_encoder` | 80.0% | 96.7% | 0.859 | 0.756 | 0.0% | 198.4 | 423.2 |

## Recall@5 / MRR@5 by stratum

| Arm | exact_identifier (n=8) | paraphrase (n=10) | semantic (n=12) |
|---|---:|---:|---:|
| `bm25_only` | 100.0% / 1.00 | 50.0% / 0.35 | 58.3% / 0.54 |
| `hashing_rrf_keyword` | 100.0% / 1.00 | 60.0% / 0.38 | 58.3% / 0.44 |
| `neural_dense_only` | 87.5% / 0.88 | 90.0% / 0.85 | 83.3% / 0.75 |
| `neural_hybrid_rrf` | 100.0% / 0.92 | 90.0% / 0.68 | 83.3% / 0.72 |
| `neural_hybrid_cross_encoder` | 100.0% / 1.00 | 100.0% / 0.88 | 91.7% / 0.75 |

## Paired comparison: `neural_hybrid_cross_encoder` vs `hashing_rrf_keyword` (exact McNemar)

- recall_at_1: candidate-only hits 9, baseline-only hits 0, p = 0.0039
- recall_at_5: candidate-only hits 8, baseline-only hits 0, p = 0.0078

## Arms

- `bm25_only`: BM25 only. Embedder `hashing-v1-384`, channels bm25, reranker `none`. Corpus indexing 0.9s; first two queries (model load / cold start) 0.01s. Misses at 5: acme-p02, acme-p05, acme-p06, acme-p07, nova-p02, acme-s02, acme-s03, acme-s06, acme-s09, nova-s02.
- `hashing_rrf_keyword`: Hashing dense + BM25 (RRF) + keyword reranker (offline default). Embedder `hashing-v1-384`, channels bm25+dense, reranker `keyword-coverage-v1`. Corpus indexing 0.9s; first two queries (model load / cold start) 0.01s. Misses at 5: acme-p02, acme-p05, acme-p06, nova-p02, acme-s02, acme-s03, acme-s06, acme-s09, nova-s02.
- `neural_dense_only`: bge-small-en-v1.5 dense only. Embedder `fastembed:BAAI/bge-small-en-v1.5`, channels dense, reranker `none`. Corpus indexing 3.5s; first two queries (model load / cold start) 0.02s. Misses at 5: acme-p05, acme-s09, nova-s02, acme-e02.
- `neural_hybrid_rrf`: Ablation: bge-small-en-v1.5 + BM25 (RRF), no reranker. Embedder `fastembed:BAAI/bge-small-en-v1.5`, channels bm25+dense, reranker `none`. Corpus indexing 3.5s; first two queries (model load / cold start) 0.02s. Misses at 5: acme-p05, acme-s09, nova-s02.
- `neural_hybrid_cross_encoder`: bge-small-en-v1.5 + BM25 (RRF) + MiniLM cross-encoder. Embedder `fastembed:BAAI/bge-small-en-v1.5`, channels bm25+dense, reranker `cross-encoder:Xenova/ms-marco-MiniLM-L-6-v2`. Corpus indexing 3.5s; first two queries (model load / cold start) 0.32s. Misses at 5: acme-s06.

## Caveats

- Small corpus (30 answerable queries over ~140 short chunks from the generated PDFs). The queries were written by the same team that wrote the corpus; treat the numbers as a regression signal and evidence of direction, not as a general retrieval-quality claim.
- Recall@k is success@k (at least one gold chunk in the top k). Gold labels are chunk-level (document + section), and both versions of a versioned policy clause count as relevant.
- Production diversity rule: at most 3 chunks of one document in the top 5 while other documents have candidates (the defense against keyword-stuffed PDFs crowding out the governing documents). It leaves Recall@k and MRR unchanged here and costs NDCG@5 up to two points, on queries whose gold chunks all sit in one document.
- Latency is the SQLite path, where BM25 and cosine run in Python over the persona's authorized rows; Postgres + pgvector moves both into the database. Neural arms add ONNX inference on CPU.
- `bge-small-en-v1.5` is fastembed's ONNX export (Qdrant/bge-small-en-v1.5-onnx-Q); queries carry the BGE retrieval instruction from the model card.

_Wall time 36.0s. Reproduce: `pip install -e ".[dev,neural]"` then `python -m evals.eval_retrieval`._
