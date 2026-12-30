# Task executor boundaries

Run the Python worker with `python -m core.svr.task_executor -i 1`.
`--index` is equivalent to `-i`; the default index is `0`. The container
entrypoint supplies a unique host/index identity. The consumer name remains
`task_executor_<index>`, and the existing metrics port calculation receives
the raw index. `-t common` selects the shared task queue; other task types
are rejected because the queue does not implement separate type partitions.

`task_executor_limiter.py` owns loop-local task, parser, embedding, storage
and graph concurrency limits. Tokenizer and image helpers import those limits
directly, without importing the worker and its parser/model initialization.

The worker uses one execution path. Source writes, metadata, accounting and
pipeline history retain the current document-task and availability guards.
TOC generation owns its thread pool; the worker drains that work before
terminal bookkeeping and queue acknowledgement, including cancellation and
exceptions. Progress logs accept an absent initial Redis value. TOC model
results accept object entries or level/title pairs and retain their original
source positions when malformed entries are discarded.

Dataset structure jobs record the result against the tenant, dataset and
task accepted by the worker. The log uses dataset metadata and checks the
current task binding under lock. A source removed during staging can invalidate
the build without preventing the failure log or queue acknowledgement.

Task timing and queue metrics are provided by `executor_metrics.py`; there
is no production replay path or retained chunk/vector comparison snapshot.

Worker, memory extraction/enqueue and tokenizer operations own newly created
LLM bundles through `llm_bundle_scope`. Nested operations close their own
bundles; the TOC thread creates its scope on its own event loop. Cleanup waits
for in-flight embedding/chat calls and drains repeated cancellation before
closing model-owned synchronous and asynchronous clients. Parallel embedding
calls retain their concurrency. Provider-specific `aclose`/`close` methods
take precedence over the standard `client`/`async_client` fallback. Cleanup
failures fail a successful operation; an existing business failure remains
primary and cleanup errors are logged. Caller-owned SQL sessions and the
Langfuse SDK's shared resource manager retain their existing ownership.
Parser-specific model construction inside parser threads remains the parser's
responsibility.

## Chunk writes and failed runs

The worker sends `DOC_BULK_SIZE` rows per store request (default 32, positive
integer). A checkpoint groups whole requests up to 256 rows, or one request
when the configured size is larger. `insert_source_chunks` keeps the document,
task and image locks until that checkpoint is visible and its IDs and counts
are committed. Parent rows precede their children and are excluded from the
counts. History probes stay bounded by the request size.

Elasticsearch and OpenSearch refresh once per worker checkpoint before the
locks are released. Direct inserts retain `wait_for`. Failure cleanup refreshes
again under the current owner's lock to find partially accepted rows, including
rows after the last successful checkpoint. Every supported store replaces rows
by chunk ID, so a failed store write is tried up to three times, 100 ms and
200 ms apart. SQL failures are not retried because their outcome is unknown.

If a batch still fails, `discard_task_chunks` removes the chunks written by the
run, corrects the counts and token ledger, and only then is the task marked as
failed. It does nothing when the task was canceled or replaced, because
identical content produces identical chunk IDs. Chunks, parents and images
that another task or document uses are kept. The error message names the step
that failed and says whether the cleanup worked.

There is no per-batch snapshot. An edit made to one of these chunks while its
document is being parsed is lost if that run fails, and so is a chunk from an
earlier parse that the run had already overwritten. A worker that is killed
leaves its chunks in place until the task is delivered again.
