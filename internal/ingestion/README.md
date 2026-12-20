# Go ingestion

## Go ingestor

Start the local JetStream profile with
`docker compose -f docker/docker-compose-base.yml --profile multirag-go up -d nats`.
The NATS client and monitoring ports default to 4222 and 8222 on loopback. Set
`nats.host`, `nats.port` and `task_executor.message_queue_type: nats` in the private
Go configuration along with the SQL connection and storage settings. Build with
`go build -o bin/multirag_server cmd/multirag_server.go` and run
`bin/multirag_server --ingestor -f /path/to/service_conf.yaml`.

The ingestor consumes durable JetStream messages on `tasks.MULTIRAG`. Set
`schema.pipeline` or `schema.dsl` to the canvas DSL. The runner resolves the
task document against the authorized dataset, then runs ingestion nodes from
the component registry. The authenticated `GET /api/v1/components?category=ingestion`
endpoint lists registered names and ports. Agent debugging cannot substitute
for a task with a document scope.

Completion records the canvas execution status. Failure logs and terminal
status commit together before acknowledgement. A failed transaction allows
redelivery. The Go consumer does not publish the returned chunks to a search
index. The production Python worker uses Redis and persists indexed chunks
before marking ingestion complete.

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
