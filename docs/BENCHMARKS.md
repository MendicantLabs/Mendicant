# Mendicant FR-NFR-01 Benchmark Report (Milestone 4)

Generated: 2026-12-29T09:13:44.031873+00:00

All numbers below are real observed measurements produced by `scripts/benchmark_m4.py` against a real
Alembic-migrated SQLite WAL database and a real `mendicant serve` subprocess (plus a local mock OpenAI SSE
provider for the streaming metric). No numbers are extrapolated or hand-estimated. Metrics that miss a
Section 13 target are reported explicitly as `DEVIATION` rather than being hidden.

## Environment and fixture

- Platform: Linux-6.18.68-x86_64-with-glibc2.36; Python 3.12.12
- CPU: AMD EPYC (2 logical CPUs); RAM: 3.91 GiB
- Working directory filesystem type: `ext4` (note: benchmark storage is this sandbox's filesystem, not necessarily an NVMe SSD on your production host)
- CPU contention caveat: this environment exposes only 2 logical CPUs. Tail latencies under 24-way concurrent claim bursts and full 2,000-node JSON serialization are measured on this small shared sandbox, not on a multi-core NVMe production server.
- Seeded rows: 1 engagement, 10,000 asset nodes, 30,000 asset edges, 50,000 exploration nodes (1,000 goals + 15,000 intents + 34,000 facts), 120,000 exploration edges, 250,000 `activity_events` rows, 25,000 traffic flows
- Fixture seed time: 9.543s (plus Alembic upgrade 0.423s); total benchmark wall time 56.875s

## Target summary

| Operation | Target | Observed | Result |
| --- | --- | --- | --- |
| Cold process start to /api/ready (proxy for container start) | cold start < 10 s | 2.265 s | PASS |
| Graph API subgraph ego 2 hops (limit 2000) | p95 < 150 ms | p95 223.602 ms (p50 201.451 ms, avg 2000.0 nodes, truncated responses 60) | DEVIATION |
| Global search /api/search (benchneedle query) | p95 < 300 ms | p95 18.359 ms (p50 16.430 ms) | PASS |
| Lineage/impact CTE depth <= 8 cycle-safe (asset graph, 10k/30k) | p95 < 200 ms | p95 188.238 ms (p50 171.233 ms, avg 6014 nodes) | PASS |
| claim_intent under 24 concurrent agent tasks | p95 < 40 ms, 0 lock errors, 0 duplicate claims | p95 579.669 ms (p50 26.275 ms), lock errors 0, duplicate claims 0, claimed 480/480 | DEVIATION |
| Short domain write tx (fact + 2 anchors + outbox row) | p95 < 30 ms | p95 5.423 ms (p50 4.841 ms) | PASS |
| SSE delivery latency commit-ack to SSE frame | p95 < 500 ms | p95 2.051 ms (p50 1.790 ms); from POST dispatch p95 12.781 ms | PASS |
| Concurrent SSE clients >= 20 tabs without blocking commits | >= 20 tabs non-blocking | 25 SSE clients, nonblocking_verified=True, write p95 95.661 ms | PASS |
| LLM streaming first delta from provider SSE chunk to UI SSE | < 100 ms | max 184.195 ms, mean 179.979 ms over 5/5 runs | DEVIATION |

Overall FR-NFR-01 target summary: **ONE OR MORE TARGET DEVIATIONS (see rows above)**.

## Detailed latency distributions (ms)

| Metric | n | p50 | p95 | p99 | mean | min | max |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Graph ego 2-hop HTTP | 60 | 201.451 | 223.602 | 237.842 | 172.936 | 106.497 | 242.100 |
| Global search HTTP (`benchneedle`) | 60 | 16.430 | 18.359 | 21.442 | 16.671 | 15.411 | 21.798 |
| Global search HTTP (`needlebucket137` fact query) | 30 | 9.797 | 10.432 | 11.530 | 9.949 | 9.517 | 11.932 |
| Asset CTE depth<=8 (cycle-safe) | 30 | 171.233 | 188.238 | 195.455 | 143.230 | 74.527 | 198.356 |
| Exploration lineage CTE depth<=8 | 30 | 606.765 | 657.360 | 693.765 | 613.082 | 598.009 | 696.328 |
| claim_intent 24 workers | 480 | 26.275 | 579.669 | 1761.439 | 120.117 | 7.349 | 2396.854 |
| Short write tx (fact + 2 anchors + outbox) | 60 | 4.841 | 5.423 | 9.399 | 5.035 | 4.626 | 9.885 |
| LLM first delta (provider chunk -> UI SSE) | 5 | 180.551 | 183.575 | 184.071 | 179.979 | 173.799 | 184.195 |
| SSE delivery after POST commit-ack | 40 | 1.790 | 2.051 | 2.168 | 1.789 | 1.162 | 2.224 |
| SSE delivery from POST dispatch (upper bound) | 40 | 11.816 | 12.781 | 17.670 | 12.077 | 11.444 | 19.428 |

## Methodology and honest caveats

- **Cold start:** Real host `python -m mendicant serve` subprocess start on pre-migrated seeded SQLite DB to HTTP 200 /api/ready (200 ms poll interval). Not a Docker container start because this sandbox has no Docker daemon.
- **Graph ego query:** HTTP GET `/api/tasks/{id}/graph/exploration?root_type=intent&max_depth=2&limit=2000` against hub intent; average returned nodes = 2000.0, responses hitting 2,000-node truncation cap = 60/60.
- **Global search implementation note:** PRD FR-NFR-01 describes search across FTS facts, assets, findings, and traffic index. Current `/api/search` implementation runs SQL `LIKE '%term%'` queries over asset values, non-retracted fact statements, and finding titles (traffic flows are NOT searched, and FTS5 is NOT used on this endpoint). Latency above is measured against that real endpoint implementation.
- **Claim concurrency:** single-worker sequential baseline p50/p95 = 8.526/9.573 ms; 24 concurrent async workers calling real `claim_intent` on file-backed SQLite WAL; distinct IDs verified = 480, duplicate claims = 0.
- **SSE delivery:** Measures client monotonic receipt of fact.recorded SSE frame minus receipt of POST /facts response (post-commit) [primary], and minus start of POST dispatch [includes HTTP POST duration]. Same-process EventBroker notified by transactional outbox.
- **Concurrent SSE tabs:** 25 concurrent authenticated SSE streams held open while executing 20 sequential HTTP fact-write POSTs; all 20 events observed on every stream = True.
- **LLM first delta:** Time from MockLLMServer first SSE chunk write timestamp (recorded inside mock _send_sse via time.time()) to browser SSE client receipt of first chat.delta_batch frame (time.time()). Cross-process shared CLOCK_MONOTONIC-independent wall clock on same host. The mock provider streams 60 small chunks with 20ms spacing, so token generation is deterministic; this measures Mendicant's provider-to-SSE forwarding path, not real model token generation speed. Post-dispatch-to-first-delta p50 = 294.37 ms.

## Reproduce

```bash
PYTHONPATH=. python scripts/benchmark_m4.py --work-dir /tmp/m4-bench \
  --out-md docs/BENCHMARKS.md --json-out docs/mendicant/benchmarks-m4.json
```
