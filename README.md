# Rust Search Lab

A local document search API in Rust with Axum, Tantivy and BM25. The service
stores an on-disk index, replaces documents by ID and reloads the searcher
after each successful commit. Search supports category filters, result counts
and bounded offset pagination. The demo binds to loopback.

## Run

```sh
cargo run --release
```

| Method | Path | Behavior |
| --- | --- | --- |
| GET | `/health` | Confirm the index opened and HTTP is listening |
| PUT | `/documents` | Commit an array of 1 to 1,000 documents with distinct IDs |
| GET | `/search?q=example&limit=5` | Return hits and total match count. Optional `category` and `offset` |

Each document has `id`, `title`, `body` and `category` string fields.
Set `INDEX_DIR` to use a different directory and `PORT` to override 18769.

## Index lifecycle and API examples

From another terminal, index one record and read it back.

```sh
curl --fail http://127.0.0.1:18769/health
curl --fail -X PUT http://127.0.0.1:18769/documents \
  -H 'Content-Type: application/json' \
  --data '[{"id":"guide-1","title":"Offline search","body":"A local index survives process restarts.","category":"guide"}]'
curl --fail 'http://127.0.0.1:18769/search?q=search&category=guide&limit=5'
```

The writer serializes updates, replaces any existing document with the same ID,
commits the batch, and reloads the reader before acknowledging success.
An invalid batch fails validation before applying changes. Restart against the
same `INDEX_DIR` to reopen committed data. Use a fresh directory when changing
the schema. Search returns 400 for malformed queries and out-of-range paging
parameters. Limits are 1–50 hits and offsets are 0–1,000.

Rankings use BM25 with a title boost. The category filter is exact. Offset
pagination can shift between requests when documents change. The development
API has no login or public-server deployment configuration.

## Local benchmark

| Measurement | Result |
| --- | --- |
| Relevance on 12 synthetic queries | BM25 **0.874 nDCG@5**, **0.750 Recall@5**, **1.000 MRR@5** |
| Baseline on the same queries | **0.877 nDCG@5** using distinct query-token overlap |
| k6, 20 virtual users across three 12 s runs | **1.004 ms median p95**, **45,142 requests/s median** |
| Forced process restart, three trials | **511 ms median** to verify the document count and latest committed update |
| Verified index after each restart | **5,001 records**. The stale version was absent. |

Relevance labels cover two graded documents per query. The index contained
36 curated synthetic documents and 4,964 unrelated generated filler documents
for the load runs. The small relevance suite shows no quality gain over the
simple baseline. The HTTP load ran from the same Windows workstation on
loopback against the release binary. These timings describe a warm local
index. Recovery starts after terminating the process and includes launching
the replacement, opening the index and verifying search results.

[Raw benchmark results](docs/results.json) · [Corpus](bench/corpus.json) · [Queries and judgments](bench/judgments.json)

## Reproduce

```sh
cargo test --locked
cargo build --release --locked
python bench/run.py --k6 /absolute/path/to/k6
docker build --target test .
```

Use Grafana k6 1.0.0 to reproduce the recorded runs. The harness opens an
isolated temporary index under `target/` and terminates only its own server
process. It does not contact AWS or require cloud credentials.

## Optional local reranker

The API can rerank the BM25 shortlist with a PyTorch cross-encoder and LangChain.
On 12 separate synthetic queries, nDCG@5 increased from 0.570 to 0.770 and
Recall@5 from 79.17% to 95.83%. At two k6 virtual users, median p95 rose from
0.502 ms to 164.877 ms. After stopping the reranker, all 12 requests preserved
the BM25 result order. See the [reranker guide and benchmark](docs/reranker.md)
for reproduction commands and the index schema change.
