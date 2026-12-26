# Go ingestion

## Go ingestor

Start the local JetStream profile with
`docker compose -f docker/docker-compose-base.yml --profile multirag-go up -d nats`.
The Go API, admin and ingestor use the same queue setting. The Python worker uses its own Redis configuration under `task_executor`.
The NATS client and monitoring ports default to 4222 and 8222 on loopback. Set
`nats.host`, `nats.port` and `ingestor.mq_type: nats` in the private
Go configuration along with the SQL connection and storage settings. Build with
`go build -o bin/multirag_server cmd/multirag_server.go` and run
`bin/multirag_server --ingestor -f /path/to/service_conf.yaml`.

When the Go API and worker both use NATS, `POST /api/v1/documents/ingest`
queues one task per document on the durable JetStream subject `tasks.MULTIRAG`.
The worker reads the document's authorized canvas or the bundled parser
template. It can also run a DSL stored in `schema.pipeline` or `schema.dsl`.
`GET /api/v1/components?category=ingestion` lists registered names and ports.
Configure PostgreSQL, JetStream, object storage, Elasticsearch and the same
tenant embedding model for both processes. The API also requires Redis for
existing task coordination. The tested storage combination is MinIO with
Elasticsearch. An unavailable NATS connection fails startup.
The tokenizer reads `RAG_DICT_PATH` or the local `resource` directory. Native PDF processing requires the `pdf_native` build
tag and the PDF libraries used by `scripts/test_go_pdf.py`.

The worker indexes document chunks and selected metadata, then commits the
task outcome, operation log and document and dataset counts before acknowledging
the message. A failed terminal transaction leaves the delivery available for
retry. Jobs already in a terminal state are acknowledged without indexing
again. The production Python worker continues to use Redis. Leave the Go API's
queue setting unset or set it to `redis` for Redis dispatch. For Milvus, keep
the Python worker and Redis enabled. Go rejects Milvus ingestion at dispatch
and worker startup because its document write path is unavailable.

Built-in Go templates cover general (including naive), book, laws, manual,
one, paper and resume. Other parser families need a supported document canvas
or Python dispatch. Missing templates fail before publication. The worker preserves existing vectors and
encodes only chunks missing a vector. Conflicting dimensions, unknown canvas
components, unsupported formats, invalid terminal payloads and partial index
writes fail the task. GraphRAG, RAPTOR, memory and evaluation tasks stay with
the Python executor. The separate chunk parsing endpoint still uses Redis.

## Local parsing and chunking

The CLI reads a JSON options object for `CHUNK` and `EXPLAIN CHUNK`.
`EXPLAIN` validates and prints the options without opening the document.

```json
{"NormalizeNewlines":true,"StripWhitespace":true,"RemoveEmptyLines":true,"SplitStrategy":"paragraph","MergeTargetSize":500,"FilterMinLength":2}
```

`chunk.Run` preprocesses text, splits it by sentence (default), paragraph or
character or fixed length, then applies optional merging and filtering.
Use `{"SplitStrategy":"length","ChunkSize":256,"Overlap":32,"DropEmpty":true,"DropDuplicates":true}`
for overlapping windows measured in Unicode code points. The size defaults to
256 and overlap is clamped to zero through size minus one. The two filters are
opt-in. They remove whitespace-only text and keep the first exact occurrence.

In an ingestion canvas set `delimiter_mode` to `length` on TokenChunker and use
`chunk_size`, `overlap`, `drop_empty` and `drop_duplicates`. Structured text
windows stay inside each input item. Images and tables keep their own identity.

`parser.GetParser(utility.GetFileType(filename), config)` requires `lib_type`.
The CLI consumes the structured result of `ParseWithResult`. `builtin` supports body
paragraph/table-cell text in DOCX, presentation-order slide text in PPTX, and
worksheet values in XLSX (shared/inline strings, coordinates and cached formula
values). It does not calculate formulas, recognize images, preserve Office
layout or reproduce rich text formatting. Blank content in a valid document can
produce empty text. Malformed archives and unavailable parts fail explicitly.
Input is capped at 32 MiB; builtin ZIP expansion, cumulative part reads and
combined Text/Markdown output each at 64 MiB, with at most 4096 ZIP entries.
Repeated part and shared-string references remain valid within those budgets.

`PARSE FILE` also routes `.md` to the `go_markdown` AST parser and
`.html`/`.htm` to the `official` HTML tree parser. Text documents use the paragraph parser. The format selects the backend.
When a config file is supplied for these formats, it must contain `lib_type`.
The CLI enforces the same 32 MiB read limit for all local formats.

The CLI defaults to `office_oxide` for Office, delegating extraction to the pinned
native binding. Supply a config with `"lib_type":"builtin"` to use pure Go. Build
with `-tags office_oxide` and the header/library prefix selected in `build.sh`.
Missing native builds, unsupported formats, open failures, text failures and
Markdown failures are errors. DOC/PPT/XLS support depends on the native library
and the actual input, and must be validated with real files. PDF parsing uses the DeepDoc adapter when built with native PDF support.
Unknown configuration keys are errors.

Native verification requires a registered fixture directory containing
`sample.doc`, `sample.docx`, `sample.xls`, `sample.xlsx`, `sample.ppt` and
`sample.pptx`, passed as `MULTIRAG_OFFICE_FIXTURES`. Run
`go test -tags office_oxide ./internal/parser/parser` with the selected
header/static-library flags. Those files are test inputs, not production data.
On macOS, use the release static archive. The tested v0.1.2 dynamic library
contains an absolute build-machine install name. The build entry point selects
the prepared static archive without rewriting the library or global caches.

Native extraction performs allocations inside the external library before Go can
check the returned Text/Markdown size. The result-size limit is not a hard
native peak-memory bound. Compressed Office inputs also receive archive-size
preflight validation, but native internals are not sandboxed by this package.
