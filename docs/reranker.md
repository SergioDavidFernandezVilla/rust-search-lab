# Local PyTorch and LangChain reranking

The default search mode remains BM25. Request `rank=hybrid` to retrieve a
Tantivy shortlist of 12 candidates and reorder it using a local MiniLM
cross-encoder. The FastAPI service uses LangChain runnable stages for
tokenization and PyTorch inference. It uses localhost and reads cached,
pinned safetensors weights. It makes no inference requests to external
providers.

The candidate window remains bounded to 12 in hybrid mode, including offset.
The REST response uses `ranking` to distinguish `bm25`, `hybrid`, and
`bm25_fallback`. The `score` field still contains the BM25 score. A successful
hybrid ranking also returns a separate `rerank_score` for each hit.
The Rust request uses a 650 ms timeout with no redirects. If the service is
unavailable, busy, too slow, or returns invalid candidate IDs, Rust preserves
the original BM25 ordering.

## Reproduce

Use Python 3.12, PyTorch 2.8.0 for CPU, and Grafana k6 1.0.0. From the repository
root inside a Python virtual environment:

```sh
python -m pip install --index-url https://download.pytorch.org/whl/cpu 'torch==2.8.0+cpu'
python -m pip install -r reranker/requirements.txt
python reranker/prefetch.py
cargo build --release --locked
python bench/rerank_eval.py --python /absolute/path/to/python --k6 /absolute/path/to/k6
```

The initial prefetch downloads the public model
`cross-encoder/ms-marco-MiniLM-L6-v2` at revision
`233902d25c440f23af6f7d6e94d2946bac0bee0a`. Keep the same cache directory for
prefetch and the benchmark. The benchmark sets offline mode and disables
LangChain tracing for the reranker. It creates an isolated index, starts and
stops both processes, and leaves existing indexes untouched.

For manual use start `python reranker/app.py`, set
`RERANK_URL=http://127.0.0.1:18770/rerank` in the Rust process environment,
then start the search API and ingest documents. Set the rank via
`GET /search?q=offline+sync&rank=hybrid&limit=5`. This schema stores bodies
for reranking. The default directory is `index-v2`. To upgrade an existing
index, ingest the source documents into a fresh directory and keep the
previous index until you verify the rebuilt one.

## Results

| Metric | BM25 | BM25 plus reranking |
| --- | ---: | ---: |
| nDCG@5 | 0.569994 | 0.769908 |
| Recall@5 | 79.17% | 95.83% |
| Median HTTP p95 across three 10-second runs | 0.502 ms | 164.877 ms |
| Median throughput across those runs | 6,545.40 requests/s | 14.85 requests/s |

The relevance test used 12 synthetic queries distinct from the original
Rust Search Lab benchmark queries. It used fixed manual labels, two per
query, alongside 5,000 synthetic indexed documents. The small corpus and
one set of labels limit the interpretation of the gain. The new latency
measurement used two k6 virtual users on one Windows workstation over
loopback. The hybrid mode ran PyTorch on CPU. There were zero fallback
responses during the three measured hybrid load runs.

After forcibly terminating the PyTorch service, all 12 hybrid requests
returned `bm25_fallback` and preserved the baseline's ordered IDs.
This test verifies service unavailability, not model failure during a
successful HTTP response or cross-host outages.

[Fixed evaluation queries](../bench/heldout-rerank.json) · [Raw results](rerank-results.json)
