# Hướng dẫn chạy OpsPilot trong VS Code + Claude Code

Mở thư mục `opspilot-fde` này trong **VS Code**, mở plugin **Claude Code** (chọn model mạnh nhất / Effort Max để tận dụng quota), rồi copy-paste từng lệnh ngắn dưới đây.

---

## Bước 1 — Chạy Phase 1 (Core Engine + Messy PDF + Hybrid RBAC RAG + HITL + 100-Case Eval + 2 Tenants)

Bạn có thể gõ slash command `/run-phase1` (nếu plugin nhận lệnh từ `.claude/commands/`) **hoặc** dán thẳng câu này:

```text
Read CLAUDE.md and docs/PHASE1_SPEC.md completely. Execute Phase 1 in FULL AUTONOMOUS ENGINEERING MODE from start to finish. Implement all modules, messy PDF generator, two YAML tenants, 100-case eval harness, and full test suite. Run make lint, make seed, make test, make eval-compare, and python -m evals.calibrate, fixing all errors yourself until 100% green.
```

---

## Bước 2 — Chạy Phase 2 (Next.js Ops Dashboard + 20+ Red-Team/Chaos Tests + Docker/CI + Case Study README)

Sau khi Bước 1 báo 100% pass, gõ `/clear` trong Claude Code để làm sạch context, rồi gõ `/run-phase2` **hoặc** dán câu này:

```text
Read CLAUDE.md, ARCHITECTURE.md, and docs/PHASE2_SPEC.md completely, then inspect the codebase. Execute Phase 2 in FULL AUTONOMOUS ENGINEERING MODE: build the Next.js Ops Dashboard (/web), write and run the 20+ adversarial red-team & chaos tests (fixing any real weaknesses found in core code), finalize docker-compose.yml and CI eval gate, and write the executive README.md + demo/interview docs. Verify backend tests, eval-compare, and frontend build all pass 100%.
```

---

## Bước 3 — Luyện phỏng vấn trực tiếp trên chính repo này (chạy sau khi xong hết)

```text
Act as a strict Staff AI Engineer & FDE hiring manager reviewing this repository.
1. Identify the top 5 architectural bottlenecks or production risks in our current codebase if we scaled this to 10M documents and 50 enterprise tenants.
2. Ask me 5 tough deep-dive interview questions specifically targeting the real trade-offs in our implementation (do NOT answer them yet — wait for my answers and critique them brutally).
```
