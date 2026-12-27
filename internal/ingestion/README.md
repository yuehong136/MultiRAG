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

`parser.GetParser(utility.GetFileType(filename))` selects the parser for a
local file. The optional CLI config must be an empty JSON object. For Office
documents the CLI returns the format, backend, plain text and Markdown from
`ParseWithResult`. A regular build uses the builtin DOCX, PPTX and XLSX
readers. They extract paragraphs and table cell text, presentation-order
slides, and worksheet values (including shared strings and cached formula
results). They do not evaluate formulas or reproduce rich text formatting.

In the ingestion pipeline, DOCX defaults to `output_format: json`. Both
Office backends use the bounded DOCX document part to emit paragraphs,
headings (`ck_type: heading`), embedded figures and escaped HTML tables in
reading order. The same fields survive in `pages`. Linked images are ignored.
An empty document produces one empty text section. A bound vision model may
add a description to an image section. With `flatten_media_to_text`, sections
keep their data but use the text type and skip vision. Select
`output_format: markdown` to receive Markdown with optional figure descriptions.

Input is capped at 32 MiB. ZIP expansion, cumulative part reads and builtin
text/Markdown output are bounded at 64 MiB each with at most 4096 entries.
The DOCX section pass also bounds its reads and output, including repeated
media and figure context. Malformed documents fail explicitly.

`PARSE FILE` routes `.md` to the `go_markdown` AST parser and `.html` or
`.htm` to the `official` HTML tree parser. Text uses the paragraph parser.
The CLI enforces the same 32 MiB read limit for all local formats.

Build with `-tags office_oxide` and the header/library prefix selected in
`build.sh` to enable the pinned native binding, including DOC/PPT/XLS.
Missing native support and extraction failures are errors. PDF parsing uses
the DeepDoc adapter when built with native PDF support.

Native verification requires a registered fixture directory containing
`sample.doc`, `sample.docx`, `sample.xls`, `sample.xlsx`, `sample.ppt` and
`sample.pptx`, passed as `MULTIRAG_OFFICE_FIXTURES`. In `sample.ppt.txt`, list
the UTF-8 slide text in reading order, one visible paragraph per line. Use
different values in the document properties. The native test compares the
full plain text after whitespace normalization and checks each Markdown
paragraph. Run
`go test -tags office_oxide ./internal/parser/parser` with the selected
header/static-library flags. Those files are test inputs, not production data.
On macOS, use the release static archive. This avoids depending on a dynamic library
with an absolute build-machine install name. The build entry point selects
the prepared static archive without rewriting the library or global caches.

Native extraction performs allocations inside the external library before Go can
check the returned Text/Markdown size. The result-size limit is not a hard
native peak-memory bound. Compressed Office inputs also receive archive-size
preflight validation, but native internals are not sandboxed by this package.
