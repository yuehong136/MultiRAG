# MultiRAG CLI (Go Version)

These commands use the Go client. The Python admin client installs a command
with the same name and has its own grammar. Use the explicit path below to
select the Go binary.

## Features

- Interactive mode and single command execution
- Recursive descent parser for SQL-like commands
- Context Engine (virtual filesystem) for intuitive resource management
- Multiple output formats: table (default), plain, json
- Support for all major commands:
  - User management: LOGIN, LOGOUT, REGISTER, CREATE USER, DROP USER, LIST USERS, etc.
  - Service management: LIST SERVICES, SHOW SERVICE, START/SHUTDOWN/RESTART SERVICE (edition capability reported by the server)
  - Role management: CREATE ROLE, DROP ROLE, LIST ROLES, GRANT/REVOKE PERMISSION
  - Dataset management via Context Engine: `ls`, `search`, `cat`
  - Model management: SET/RESET DEFAULT LLM/VLM/EMBEDDING/etc.
  - And more...

## Usage

### Build and run

```bash
go build -o multirag-cli ./cmd/multirag-cli.go

# Interactive REPL (user mode by default; --admin for admin mode)
./multirag-cli

# Single command (SQL, use quotes)
./multirag-cli -t "$MULTIRAG_API_TOKEN" "LIST DATASETS"

# Single command (Context Engine, no quotes)
./multirag-cli -t "$MULTIRAG_API_TOKEN" ls datasets
```

Connection flags: `-h host:port`, `-u/--user`, `-p/--password`, `-t/--token`,
`-f/--config <multirag.yml>`, `-o/--output table|plain|json`, `--admin`.

### Connection registry and private configuration

The active API connection starts as `default`. Named API profiles and the
independent admin connection can be inspected and edited in either mode:

```sql
ADD API 'staging' HOST '127.0.0.1:9480';
LIST API SERVER;
SHOW API SERVER 'staging';
USE API 'staging';
USE API 'default';
DELETE API 'staging';
ADD ADMIN HOST '127.0.0.1:9481';
USE ADMIN;
SHOW ADMIN SERVER;
SHOW CURRENT;
SAVE CONFIG AS '/private/path/multirag.yml';
```

Registry commands require a terminating semicolon and reject trailing statements.
`USE API 'name';` selects an existing profile; `USE ADMIN;` requires a configured
admin connection. A failed selection leaves the current connection intact.
The active API profile cannot be deleted. Existing `\admin` / `\user` commands
select the configured admin or most recently selected API profile. Selection
preserves each connection's login token and model, closes the previous client's
idle connections and rebinds HTTP, Context Engine and inference requests.
`LOGIN ADMIN 'email' PASSWORD 'password';` is available in
admin mode. Use `LOGIN USER` on API connections. Admin logout uses POST.
A failed logout retains the session.

The YAML file keeps the default API connection in the existing top-level `host`,
`api_key`, `user_name`, `password`, `key_file` fields. Additional profiles are a mapping under
`api_servers`, with the same connection fields. `admin_server` is a separate
connection block; admin startup reads it only when `-f/--config` is explicit and
never reads API credentials as admin credentials. Command flags override config.
API tokens and username/password are mutually exclusive in each API profile.
Relative `key_file` paths resolve from the CLI working directory. Switching
preserves each profile's key. It does not log in automatically; use `LOGIN USER` or `LOGIN ADMIN`
when the selected profile has no session.

`SAVE CONFIG AS` writes a real YAML file by private temporary file, sync and atomic
rename, with mode 0600. It persists configured credentials and current endpoints;
login session tokens and passwords entered at a login prompt are not persisted.
Symlink or non-file destinations fail. Parent directories must already exist.
Inspection reports credential presence as booleans and never prints their values
or lengths. Commands containing token/password/key fields stay out of history.
Keep credential-bearing config files outside the repository.
Interactive history defaults to `~/.multirag_cli_history`; `MULTIRAG_CLI_HISTORY`
can select an isolated history file without changing the user's home directory.

Login failures report the HTTP status or Go/Python business code once. Raw
authentication response messages and transport diagnostics are withheld from
terminal output; callers can inspect wrapped transport/JSON causes. A failed
login preserves the current session, and interactive startup retains three attempts.

`-o/--output` and `--admin` work before or after the command. Context Engine flags
such as `search -t 0.5` and `ls -n 5` remain subcommand options. `RETRIEVE` uses the
same SQL options as `SEARCH ... ON DATASETS`. For examples see [Dataset retrieval](#dataset-retrieval) for examples of both forms.

### Server keys

Login, registration and admin password operations use the built-in distribution
RSA public key. Set `key_file` per profile for a different server. Before the
command, `-k FILE` or `--key FILE` overrides the initial server's key. Invalid
files fail the password operation. After `skills`, `--key` is an idempotency
key. After `search`, `-k` sets the result count.

A host or port override does not forward saved credentials to a different endpoint.
Switch profiles to change an authenticated connection in the REPL.

For bearer authentication use `-t` or `api_key`. In the user REPL,
`SET KEY 'value';` validates the credential against the current server before
changing it. `SHOW KEY;` reports a masked token for the active API server. It fails if no API key is selected. `RESET KEY;` clears that server's API key. `CREATE KEY;` selects the new credential in memory. `LIST KEYS;` reports timestamps and selection without printing credentials. `DROP KEY 'value';` clears the selection if it was deleted. Saved configuration can
contain credentials and should be kept private.

### Provider instances and defaults

In user mode, add a provider before creating its instances. Renaming keeps model
IDs, credentials and tenant defaults. Use an explicit empty key to clear a local
credential. The stored connection check uses GET. A credential probe uses POST.

```sql
ADD PROVIDER 'vllm';
ADD PROVIDER 'vllm' INSTANCE 'primary' KEY '' URL 'http://localhost:8000/v1';
ALTER PROVIDER 'vllm' INSTANCE 'primary' NAME 'backup';
CHECK INSTANCE 'backup' FROM 'vllm';
LIST PROVIDER 'vllm' INSTANCE 'backup' MODELS SYNC;
```

Use `LIST PROVIDER 'OpenAI' INSTANCE 'team-east' MODELS;` to read the configured
instance. Python returns installed models. The Go service also merges catalog
entries with the instance's stored status and custom models. Adding `SYNC` in
user mode sends a GET with `supported=true` to read supported models without
installing them or changing defaults.

In user mode, `LIST PROVIDER 'Gitee' INSTANCE 'one' TASKS;` lists parse task
IDs and statuses for the selected instance. Use the catalog name `GiteeAI`
on the Python server. Unsupported providers return an error. Use `SHOW PROVIDER 'Gitee' INSTANCE 'one' TASK 'job-1';` for individual results.

Create resources in user mode with a quoted name.

```sql
CREATE PROVIDER 'New API' INSTANCE 'local' KEY '…' URL 'https://gateway.example/v1' MODEL 'chat embed' WITH TOKENS 8192 CHAT, TOKENS 4096 EMBEDDING;
CREATE AGENT 'Research';
CREATE CHAT 'Support';
CREATE SEARCH 'Library';
CREATE MEMORY 'Notes';
LIST MEMORIES;
CREATE DATASET 'Manuals';
CREATE DATASET 'Custom' WITH EMBEDDING 'embed@local@New API' PARSER 'naive';
```

A dataset created by name uses the tenant's default embedding and the naive parser.
Use `DROP DATASET 'Manuals';`, `DROP CHAT 'Support';`, `DROP AGENT 'Research';`,
`DROP SEARCH 'Library';` or `DROP MEMORY 'Notes';` to delete a single resource.
A name must match exactly one visible resource. Listing a shared resource does
not grant permission to delete it. Use the Python service for managed memories.

On the Python server, New API instances require an initial model declaration.
List model names separated by spaces and give each a comma-separated configuration
in matching order. Supported types are `CHAT`, `VLM`, `EMBEDDING`, `RERANKER`,
`ASR` and `TTS`. The first model is probed before the server saves the instance.

Agents start with a Begin component. Memory creation uses the enabled chat and
embedding defaults and stores raw messages. On Python servers a registered
embedding ID also works directly. Replace `PARSER 'naive'` with `PIPELINE 'name'`
or a pipeline ID for a dataflow dataset. A name must identify one visible pipeline.
For providers requiring a credential, place `KEY '…'` before `URL`. The existing
`ADD PROVIDER … INSTANCE … KEY …` syntax remains available.

Both modes can read the provider and model catalogs. In admin mode, role defaults
(`SHOW ROLE 'staff' DEFAULT MODELS;`, `SET ROLE 'staff' DEFAULT CHAT '42';` and
`RESET ROLE 'staff' DEFAULT CHAT;`), provider changes and instance operations
require the enterprise edition. The open-source server returns HTTP 501 for them.
User mode only changes models in the caller's owned tenant.

### Admin usage reports

`SHOW USER 'email' SUMMARY;` and `SHOW USERS SUMMARY;` respect the supplied
`_order` for summary metrics. Filtered lists such as `LIST USERS STORAGE TOP 3;`
use `_columns` for table and plain output. Additional columns follow alphabetically.
Rendering hides ordering metadata. An enterprise edition notice is a command error.

`SHOW USER 'email' STORAGE;`, `SHOW USER 'email' INDEX;` and
`SHOW USER 'email' QUOTA;` require an admin session and enterprise data.
The open-source server returns an edition notice and the command fails.
With metric data available, table and plain output follow the supplied
`_order` and append remaining scalar metrics alphabetically. Index details
show document counts, dataset size and store size separately. Quota columns
are Metric, Used and Limit. JSON output contains summary and detail arrays
when present, or a row array for quota.

### Provider credential checks

User mode can check a provider without saving an instance:

```sql
CHECK PROVIDER 'vllm' REGION 'default' KEY '' URL 'http://localhost:8000/v1';
```

Region, key and optional base URL reach the Go provider connection endpoint.
Unknown regions fail. Credential commands are omitted from REPL history, and
single-command failures return a nonzero exit without displaying provider bodies
or credentials. A terminating semicolon is required by the parser; single-command
mode follows its existing automatic semicolon behavior.

### Dataset chunks and metadata

User-mode chunk reads and updates require the dataset and document identity.
Dataset references may be non-nil UUIDs (including 32 hexadecimal digits) or exact, unambiguous names. Statements use
a terminating semicolon; single-command mode adds one when omitted.

```sql
GET CHUNK 'chunk-id' OF DOCUMENT 'document-id' IN DATASET 'knowledge';
GET METADATA OF DATASET 'knowledge' 'another dataset';
UPDATE CHUNK 'chunk-id' OF DOCUMENT 'document-id' IN DATASET 'knowledge' SET '{"content":"updated","available":false}';
REMOVE TAGS 'obsolete', 'old' FROM DATASET 'knowledge';
REMOVE CHUNKS 'chunk-one' 'chunk-two' FROM DOCUMENT 'document-id' IN DATASET 'knowledge';
DELETE METADATA OF DOCUMENT 'document-id' KEYS '["obsolete"]';
CREATE CHUNK STORE FOR DATASET 'knowledge' VECTOR SIZE 384;
DROP CHUNK STORE FOR DATASET 'knowledge';
CREATE METADATA STORE;
DROP METADATA STORE;
INSERT CHUNKS FROM FILE 'chunks.json';
INSERT METADATA FROM FILE 'metadata.json';
```

`GET CHUNK` uses the dataset/document path and includes disabled chunks while
retrieval retains its availability filter. Metadata requires authorization for
every requested dataset and returns field/value/document mappings; `-o json`
preserves this object, while table/plain output lists its values deterministically.
Chunk IDs in `REMOVE CHUNKS` are space separated. The dataset/document URL scope
is authoritative. `DELETE METADATA` accepts distinct non-empty literal keys;
`KEYS '[]'`, null, empty strings and duplicates are rejected. Omit `KEYS` to delete
that document's entire metadata row. Removing its last key also removes the row;
removing absent keys leaves it unchanged. SQL dataset access is required before
reading or writing the document store.

Store commands use `/api/v1/tenant/chunk_store` and `metadata_store`. ES chunk
stores share a tenant index, so dropping one removes only that dataset's chunks.
Metadata store commands address the authenticated user's own tenant. For file imports,
the CLI reads a regular local JSON file up to 32 MiB and uploads its contents.
The Go server rejects `file_path` requests. Both forms require a nonempty `chunks`
array with unique `kb_id` and `id` pairs. For chunks, supply `knowledgebase_id`
and a `doc_id` per row. The dataset creator or owning tenant can import chunks.
Optional `index_name` and `table_name` must match the server-derived namespace.
For metadata, `id` identifies a document within the authenticated user's tenant.
The old `DATASET TABLE` / `METADATA TABLE` grammar and Go management route names
have been retired with their CLI consumers. Tag removal uses the dataset
REST endpoint and validates the full tag list before writing. Store errors are
returned to the caller; multiple tag removals may partly complete on a later
storage failure, so retrying the same tags is supported.

For a configured local document-parser provider, model declarations accept
`DOC_PARSE`. File submission and task polling keep the standard syntax:

```sql
ADD MODEL 'pipeline' TO PROVIDER 'mineru_local' INSTANCE 'one' DOC_PARSE TOKENS 8192;
PARSE WITH 'pipeline@one@mineru_local' FILE './document.pdf';
SHOW PROVIDER 'mineru_local' INSTANCE 'one' TASK 'task-id';
```

The local parser requires a configured instance URL. Submission returns a pending
task; poll the task for completed segments. Its URL submission and task listing
capabilities remain unavailable.

Provider parsing via `PARSE WITH 'model@instance@provider' FILE 'path';`
submits file bytes to Go `/api/v1/file/parse`. It uses user credentials and
returns the provider task status. Dataset attachment is a separate command.

`PARSE FILE 'path';` invokes the local file parser. Markdown and HTML print
their trees. Office returns extracted text and Markdown and uses the native
`office_oxide` backend by default. To select the built-in OOXML backend,
use `PARSE FILE 'path' WITH 'config.json';` with
`{"lib_type":"builtin"}`. See the [local ingestion guide](../ingestion/README.md)
for chunk commands and format limits.

## Architecture

```
internal/cli/
├── cli.go              # REPL, connection arguments and common command dispatch
├── filesystem_command.go # API-mode filesystem command execution and rendering
├── client.go           # MultiRAGClient + ExecuteCommand dispatch + httpClientAdapter
├── http_client.go      # HTTP client for API communication
├── lexer.go            # Lexical analyzer
├── parser.go           # Recursive descent parser (shared leaves)
├── admin_parser.go     # Admin command grammar
├── user_parser.go      # User command grammar
├── common_command.go   # Commands shared by admin/user (login, logout, ping, ...)
├── admin_command.go    # Admin command executors
├── user_command.go     # User command executors
├── response.go         # ResponseIf types (table/plain/json rendering)
├── table.go            # PrintTableSimpleByFormat
└── contextengine/      # Context Engine (virtual filesystem)
    ├── engine.go       # Core engine: path resolution, command routing
    ├── types.go        # Node, Command, Result types
    ├── provider.go     # Provider interface + path helpers
    ├── dataset_provider.go  # Dataset provider (datasets / documents / retrieval)
    ├── file_provider.go     # File manager provider
    └── utils.go        # Helper functions
```

## Context Engine

The Context Engine provides a unified virtual filesystem over MultiRAG's existing
RESTful APIs. Filesystem commands require API user mode in both the interactive
shell and the single-command CLI.

### Supported paths

| Path | Description |
|------|-------------|
| `datasets` | List all datasets |
| `datasets/{name}` | List documents in a dataset |
| `datasets/{name}/{doc}` | Document info |
| `{folder}` / `files/{folder}` | File manager folders/files |
| `skills` / `skills/{space}` | Skill search |

### Commands

#### `ls [path] [-n limit]` — list nodes

```bash
ls                              # List root (providers and file_manager folders)
ls datasets                     # List all datasets
ls datasets/kb1                 # List documents in dataset kb1
ls datasets -n 50               # List 50 datasets
```

#### `search <query> [path] [-n number]`

In the interactive client, use one path without a trailing semicolon. The
default is `datasets` (the visible datasets returned by the listing). Use
`datasets/<name>` for one dataset. For multiple datasets repeat `-d` with
each full dataset path or use [SQL retrieval](#dataset-retrieval).

```text
search "machine learning"
search "AI" datasets/test -n 20
search -q "AI" -d datasets/test1 -d datasets/test2 -n 20
search -q "RAG" -k 20 -t 0.5
search "release checklist" skills/SPACE_ID -n 5
search "report" files -n 20
```

Use `-q/--query` for the query and `-d/--dir` for each directory when using
flags. `-n/--number` (also `-k/--top-k`) takes a positive integer, default 10.
For datasets it caps returned chunks. For `files` it sets the first page size
before filtering file names. For `skills` it selects the search page size. Replace
`SPACE_ID` with an accessible space ID.
Dataset similarity defaults to 0.2. Use `-t/--threshold` after `search` for a
positive threshold up to 1. Use SQL for an explicit zero threshold.
Use `-o json` for JSON output.

`search "AI" datasets 'test1' 'test2'` has extra positional arguments.
`search "AI" datasets/test WITH top_k 20` mixes the two grammars. Both fail
before lookup. Use `search --help` for the available flags.

#### `cat <path>` — show a text file's content

```bash
cat files/docs/notes.md          # Show file content
cat datasets/kb1/document.pdf     # Error: not a text file / not yet supported
```

## Command Examples

```sql
-- Authentication
LOGIN USER 'admin@example.com';
LOGOUT;

-- User management
REGISTER USER 'john' AS 'John Doe' PASSWORD 'secret';
LIST USERS;

-- Admin mode: ingestion task summaries (read-only)
LIST TASKS;
SHOW USER 'john';

-- Service management
LIST SERVICES;
SHOW SERVICE 1;
PING;

-- Dataset / model management
LIST DATASETS;
SET DEFAULT LLM 'gpt-4';
RESET DEFAULT CHAT MODEL;

-- Meta commands
\?          -- Show help
\q          -- Quit
\format json -- Set output format
\c          -- Clear screen
```

## Parser Implementation

The parser uses a hand-written recursive descent approach instead of go-yacc for:
- Better control over error messages
- Easier to extend and maintain
- No code generation step required

The parser structure follows the grammar defined in the Python version, ensuring full syntax compatibility.

## Skills asset library

`skills help` lists the standalone asset commands (`multirag-assets-v1`). These
commands use the explicit `/api/v1/skill-assets` namespace. Upgrade the backend
to expose that namespace before upgrading the CLI. `/api/v1/skills` is a deployment
alias and is never probed to guess its protocol. Python and Go own independent
data; the legacy Go asset protocol may be read-only during source convergence.
The first release accepts local directories and ZIP archives and never executes
package code. It does not connect the existing MCP tool selector to skills.

```bash
./multirag-cli -t "$MULTIRAG_API_TOKEN" skills create-space "Team skills"
./multirag-cli -t "$MULTIRAG_API_TOKEN" skills install SPACE_ID ./my-skill my-skill 1.0.0 --activate --key install-1
./multirag-cli -t "$MULTIRAG_API_TOKEN" skills wait OPERATION_ID
./multirag-cli -t "$MULTIRAG_API_TOKEN" skills list SPACE_ID
./multirag-cli -t "$MULTIRAG_API_TOKEN" skills download SPACE_ID VERSION_ID ./skill-1.0.0.zip
```

Commands print JSON with decimal-string model IDs. Long operations print their
idempotency key to stderr before sending and return an accepted operation ID;
acceptance is not successful completion. `wait` returns nonzero for failed or
partial operations. After an uncertain request, reuse `--key` or inspect the
operation; synchronous creates require a list/readback before retrying.
Downloads publish only complete bytes and refuse to overwrite existing files.

Configure exact embedding/rerank model IDs using `skills models`, `skills config
SPACE_ID`, and `skills set-config SPACE_ID config.json` (include the current
`revision`). Explicit `skills reindex SPACE_ID` publishes the new configuration
only after index verification. Search supports keyword/vector/hybrid; empty
queries require keyword mode. See [the shared contract](../../docs/skills/CONTRACT.md).

## Skills core

`skill-core` and the Skills context provider use the fixed `/api/v1/skill-core`
protocol on either backend. Every operation names a real space; there is no
implicit default. IDs are decimal strings for models and opaque strings for
spaces. Use an existing unique space name or its ID in context paths.

```bash
./multirag-cli -t "$MULTIRAG_API_TOKEN" skill-core create-space "Team skills"
./multirag-cli -t "$MULTIRAG_API_TOKEN" skill-core set-config SPACE_ID config.json
./multirag-cli -t "$MULTIRAG_API_TOKEN" install-skill SPACE_ID ./my-skill --version 1.0.0
./multirag-cli -t "$MULTIRAG_API_TOKEN" ls skills/SPACE_ID
./multirag-cli -t "$MULTIRAG_API_TOKEN" cat skills/SPACE_ID/my-skill/SKILL.md
./multirag-cli -t "$MULTIRAG_API_TOKEN" skill-core search SPACE_ID "matching query"
./multirag-cli -t "$MULTIRAG_API_TOKEN" skill-core reindex SPACE_ID
./multirag-cli -t "$MULTIRAG_API_TOKEN" uninstall-skill SPACE_ID my-skill
```

Core installation accepts a local directory with a root SKILL.md; remote sources,
force replacement and ZIP installation belong to separate commands or future
scope. Core versions are directories: reindex selects the highest numeric
three-part version. No immutable version ID or operation ID is fabricated.
Listing uses the complete Files tree even before indexing, with pagination.
An upload followed by indexing failure returns an error explaining that files
remain saved and reindex is needed. Uninstall issues one Files delete request;
the backend coordinates index cleanup. A delete-space 202 remains pending until
the space becomes unavailable. See [the core contract](../../docs/skills/CORE_CONTRACT.md).

`LIST TASKS;` requires `--admin` and an authenticated administrator session.
It calls `GET /api/v1/admin/tasks`; user mode rejects this command. Empty task
lists return an empty array. `chunk_count` counts whitespace-separated chunk IDs,
including zero for missing IDs. Task logs and chunk contents are not included.

## Dataset retrieval

In an API user session, use `RETRIEVE` with `ON DATASETS` for SQL-style
retrieval. `SEARCH ... ON DATASETS ...` is also accepted. In the interactive
client end the statement with a semicolon. From a shell pass the entire SQL
statement as one quoted argument. Use `RETRIEVE --help` to see the options.

```bash
./multirag-cli -f /path/to/private.yml "RETRIEVE 'AI' ON DATASETS 'test' WITH top_k 1;"
./multirag-cli -f /path/to/private.yml search "AI" datasets/test -n 20
```

Replace sample names, document IDs, model selectors and saved search IDs with
values available to your user. The first two commands select the same datasets.

```sql
RETRIEVE 'AI' ON DATASETS 'test1, test2';
SEARCH 'AI' ON DATASETS 'test1' 'test2';
RETRIEVE 'AI' ON DATASETS 'test' WITH page 2 page_size 20 top_k 50 similarity_threshold 0.5 vector_similarity_weight 0.0 keyword true use_kg false;
RETRIEVE 'AI' ON DATASETS 'test' WITH doc_ids ['doc_a', 'doc_b'] cross_languages ['Chinese'];
RETRIEVE 'AI' ON DATASETS 'test' WITH meta_data_filter '{"method":"auto"}';
RETRIEVE 'AI' ON DATASETS 'test' WITH meta_data_filter '{"method":"manual","manual":[{"key":"author","op":"is","value":"Luo"}]}';
RETRIEVE 'AI' ON DATASETS 'test' WITH rerank_id 'model@instance@provider';
RETRIEVE 'AI' ON DATASETS 'test' WITH tenant_rerank_id 42;
RETRIEVE 'AI' ON DATASETS 'test' WITH search_id 'saved';
```

The client resolves names via `GET /api/v1/datasets` and sends `dataset_ids`
to `POST /api/v1/datasets/search` with Bearer authentication. Ordinary,
sequential and concurrent benchmark requests share the same payload.
Separate `WITH` options with spaces.

| Option | Value and effect |
| --- | --- |
| `page`, `page_size` | Positive integers. `page_size` maps to `size`. |
| `top_k` | Candidate limit. Use positive values up to 2048 across backends. The Go API also accepts 0. |
| `similarity_threshold`, `vector_similarity_weight` | Finite numbers from 0 to 1. The CLI sends 0.2 and 0.3 by default. |
| `keyword`, `use_kg` | Unquoted `true` or `false`. Use graph search without document filters, metadata filters or a saved search. |
| `doc_ids`, `cross_languages` | Bracketed lists of distinct, nonempty quoted strings. Explicit `[]` is preserved. `doc_ids []` requests no documents. Omit it for unrestricted document selection. |
| `tenant_rerank_id`, `rerank_id` | Choose one positive numeric model ID or one quoted model selector. |
| `meta_data_filter`, `search_id` | A quoted JSON object or a quoted saved search ID, respectively. The server validates saved settings and supported combinations. |

Automatic metadata filtering needs a configured chat model. Manual filtering
reads predicates from `manual`.

Unknown or duplicate options, malformed lists such as `doc_ids ['a',]`, and
duplicate dataset names fail before lookup. Use `'test1, test2'` or
`'test1' 'test2'` for dataset names. The brackets are for list options only.

## Custom models

Custom models can be added or removed in one atomic request:

```sql
ADD MODEL 'chat-model embed-model' TO PROVIDER 'vllm' INSTANCE 'local' CHAT VISION THINK TOKENS 0, EMBEDDING;
DELETE PROVIDER 'vllm' INSTANCE 'local' MODELS 'chat-model embed-model';
EMBED TEXT 'hello' WITH 'embed-model@local@vllm';
EMBED TEXT 'hello' WITH 'embed-model@local@vllm' DIMENSION 0;
```

For `ADD MODEL`, put the capabilities directly after the instance name. Keep
`WITH` only for the initial model declaration in `CREATE PROVIDER`. Each
whitespace-separated model name has one comma-separated option group.
`TOKENS` is optional and defaults to explicit `0`; repeated options and duplicate
names are rejected. Single-model syntax follows the same batch path. Model or instance identifiers used by other commands retain
their existing numeric and composite selector contracts. Embedding `DIMENSION`
may be omitted; explicit `0` is sent to request the provider default dimension.

## Media commands

`ASR WITH 'model@instance@provider' AUDIO './speech.wav';`,
`TTS WITH 'model@instance@provider' TEXT 'hello';` and
`OCR WITH 'model@instance@provider' FILE './image.png';` use the protected media APIs.
OCR also accepts `URL 'https://example.com/image.png'` instead of `FILE`; the provider
fetches the image. Gitee supports both inputs. File input is limited to 20 MiB and
media calls to 120 seconds. Drivers without the requested capability return code 501.
ASR/TTS accept a `STREAM` prefix. `CHAT ... AUDIO './speech.wav';` sends base64 audio.
Files are bounded to 20 MiB; audio input supports WAV/MP3. TTS returns base64 audio,
including under `-o json`, and does not automatically write a local file.

MiniMax supports TTS and streaming TTS; FishAudio supports TTS, streaming TTS and
ASR; OpenRouter supports TTS. FishAudio streaming ASR and OpenRouter streaming TTS
return **501 unsupported**. Gitee implements OCR for file and URL inputs. A catalog
entry alone does not enable a driver capability. Missing results, provider errors,
failed/truncated streams and nonzero business codes fail the CLI command. See the
[Go media contract](../../docs/ragflow-porting/go-media.md) for payloads and the
controlled-adapter verification boundary.

An explicit empty `text` is valid for silent audio or a blank page; missing/null
text and streams without any result event fail.


## LocalAI and Voyage AI

Use the canonical provider names `LocalAI` and `Voyage AI`. LocalAI instances need
an explicit tenant base URL (for example `http://127.0.0.1:8080/v1`); their API key
is optional. The Go driver supports history chat, SSE, embeddings, reranking,
model discovery and connection checks. The three reasoning response fields
`reasoning_content`, `reasoning` and `thinking` are read in that order.

Voyage AI supports embeddings and reranking only. It sends `output_dimension`
and `top_k` on those endpoints. Discovery and connection checks return an error
without spending quota on an inference probe. Neither provider declares a Go
media capability. Provider HTTP acceptance with controlled responses establishes
the adapter contract; live provider quality and production behavior need separate
verification.

ASR and TTS accept `PARAM` with a quoted JSON object (up to 64 KiB). The object is
sent as `asr_config.params` or `tts_config.params`; model identity, credentials,
input bytes/text and streaming cannot be overridden through it. ASR reads the
client file and uploads its bytes, never a path for the server to open.

```sql
TTS WITH 'speech-2.8-hd@voice@MiniMax' TEXT 'hello' PARAM '{"voice_setting":{"voice_id":"English_radiant_girl","speed":1},"audio_setting":{"sample_rate":32000}}' FORMAT wav SAVE './audio';
STREAM TTS WITH 's2-pro@voice@FishAudio' TEXT 'hello' PARAM '{"reference_id":"voice-id"}' FORMAT mp3 PLAY;
ASR WITH 'transcribe-1@voice@FishAudio' AUDIO './speech.wav' PARAM '{"language":"en","ignore_timestamps":true}';
```

TTS `FORMAT` overrides the format in provider params and preserves other nested
settings; otherwise known format fields in params apply, with MP3 as the default.
`SAVE 'directory'` creates a private audio file in that directory and returns
`saved_path`. Filenames are sanitized and unique, including models containing `/`.
`PLAY` explicitly invokes macOS `afplay`, or installed `mpv`/`ffplay`; player failure
fails the command. PLAY alone uses a temporary file and removes it after playback.
Without SAVE or PLAY the command returns audio without creating a local file.

MiniMax streams require successful business codes and final `data.status=2`;
repeated final aggregate audio is validated and not appended twice. FishAudio's
SSE endpoint uses a clean EOF after complete events. The API emits its own done
only after provider completion; malformed chunks, transport errors, partial SSE
frames, cancellation and failed senders remain errors. These adapters were verified
with controlled provider HTTP, not real supplier credentials.


### System variables and log levels

An active administrator session is required in either mode. Tenant API keys
cannot read or change global settings. In user mode, quote the name and value,
for example `SHOW VAR 'mail.';` and `SET VAR 'mail.port' '0';`.
Both modes support `LIST VARS;`, `LIST ENVS;`, `SHOW LOG LEVEL;` and
`SET LOG LEVEL ERROR;`. The Go process has one log level. The Python process
defaults to its root logger. The API routes use `/system` and the admin routes
use `/admin`, followed by `/variables`, `/environments` or `/config/log`.

In `--admin` mode, use `LIST VARS;`, `SHOW VAR mail.;`, and
`SET VAR mail.port 0;`. `SET VAR mail.use_tls false;` preserves false, and
`SET VAR mail.password '';` writes an explicit empty string. `SHOW VAR` sends
the escaped Base64 name as a GET path segment and uses exact-name priority before literal
prefix matching. Invalid values and denied requests return a nonzero process exit.
`RESET DEFAULT CHAT MODEL;` clears your default for this capability.
Other supported selectors are `VISION`, `EMBEDDING`, `RERANK`, `ASR`, `TTS`
and `OCR`.

The [variable types and examples](../../admin/client/README.md#系统变量admin)
apply to both CLI implementations.


`LIST DATASET '<dataset-id-or-name>' DOCUMENTS;` returns the authorized document page
with token/chunk counts, parser configuration, pipeline/author names and timestamps.
Run states use `UNSTART`, `RUNNING`, `CANCEL`, `DONE`, and `FAIL`. Documents without
file links remain visible, and multiple file links do not duplicate a document.

`LIST DATASET 'name' FILES;` resolves an exact dataset name and reads the
default document page. Ambiguous names require an ID.
`LIST DATASET 'name' INGESTION TASKS;` and `LIST INGESTION TASKS FROM 'dataset-id';`
scope your ingestion tasks to one dataset. Omit `FROM` to see all your tasks.
The tasks endpoint takes a JSON GET body containing `dataset_id` or null.

Use `REMOVE INGESTION TASKS 'id1 id2';` for up to 100 distinct job IDs.
The server verifies ownership, dataset access and job state before removing
the whole selection. Active jobs and Python jobs whose chunk IDs are still
needed for a rerun cannot be removed. Documents and indexed chunks are retained.

## Bedrock and FuturMix

Bedrock instances may omit `URL`: runtime and control endpoints are derived from
`bedrock_region` in the credential JSON. An explicit `REGION` overrides that value;
`default` keeps the credential region. A URL override applies to both runtime and
model discovery for that instance. The instance name is never used as an AWS
region. For example:

```sql
ADD PROVIDER 'Bedrock' INSTANCE 'office' KEY '{"auth_mode":"access_key_secret","bedrock_ak":"YOUR_ACCESS_KEY","bedrock_sk":"YOUR_SECRET_KEY","bedrock_region":"us-east-1"}';
CHAT WITH 'anthropic.claude-3-5-sonnet-20241022-v2:0@office@Bedrock' MESSAGE 'hello';
```

The Go Bedrock driver supports text Converse and binary streaming. A single
`MESSAGE` uses scalar text; media and repeated content parts retain structured
payloads and require a provider that supports them. Native credentials and endpoint
selection remain bound to each SQL instance, including the existing two-part
legacy model reference path.

FuturMix instance creation saves its configuration without an inference probe.
`LIST PROVIDER 'FuturMix' INSTANCE 'office' MODELS;` reads the static catalog with normal API
authentication. Dynamic `MODELS SYNC` and `CHECK INSTANCE` remain
unsupported and do not call an undocumented endpoint or spend inference quota.

### Provider details and balance

`SHOW PROVIDER 'GiteeAI';` reads provider details on the Python API.
`SHOW PROVIDER 'GiteeAI' INSTANCE 'one';` reads one saved instance.
Append `BALANCE` before the semicolon to retrieve the account balance with
that instance’s credentials. The [provider guide](../../api/db/services/MODEL_PROVIDERS.md)
describes supported protocols, quota units and access restrictions.
`SHOW PROVIDER 'ZHIPU-AI' MODEL 'glm-5.2';` looks up the provider preset.

### Static model metadata

`LIST MODELS;` lists the global static catalog; `SHOW MODEL 'baai/bge-m3';`
looks up a canonical name or alias. These commands work in user and admin modes
and use their corresponding authenticated endpoints. The catalog describes
capabilities; entries do not identify configured tenant instances or authorize
inference. `LIST PROVIDER 'provider' MODELS;`, the instance form, and
`LIST PROVIDER 'provider' INSTANCE 'instance' MODELS SYNC;` keep their provider scopes.
The usual `-o json` and `\format json` output settings apply.

HTTP consumers use `GET /api/v1/all-models` with optional zero-based `page` and
`page_size` query parameters (size zero means all and requires page zero).
Responses contain `data` and `total`; the last page is clamped and a page past
the end returns an empty array. Negative, overflowing, repeated, empty or malformed
parameters fail explicitly. Detail uses `/api/v1/all-models/<selector>`.
Encode the UTF-8 name or alias using standard base64 and escape it as a URL path segment. Admin consumers use the
same paths beneath `/api/v1/admin`. No GET request body is required.

### Numeric model bindings and local ingestion

Inference accepts either a saved positive `tenant_llm` integer ID or the existing
`model@instance@provider` reference. IDs remain integers through JSON encoding;
UUID entity IDs are not model binding IDs. The Go service authorizes the owning
active tenant and model type before using saved credentials or endpoints.

```sql
CHAT WITH '101' MESSAGE 'hello';
EMBED TEXT 'hello' WITH '102' DIMENSION 0;
SET DEFAULT LLM '101';
LIST DEFAULT MODELS;
```

Default selection uses `/api/v1/models/default`; the GET response has
`data.models`. Name selection clears an earlier numeric default for the same
capability. `/all-models` remains the static catalog, while `/models` lists the
current tenant's numeric bindings and enabled provider-instance models. Catalog
rows without a stored numeric binding retain their name reference.

Local transformations require user mode and work without a login or HTTP server:

```sql
PARSE FILE 'document.docx';
PARSE FILE 'document.xlsx' WITH 'parser.json';
CHUNK 'document.txt' WITH 'pipeline.json';
EXPLAIN CHUNK 'document.txt' WITH 'pipeline.json';
```

Parser configuration is a JSON string map, for example `{"lib_type":"builtin"}`.
The default builtin backend extracts DOCX, PPTX and XLSX content. An explicitly
selected `office_oxide` backend requires its native build. Unsupported formats or
configuration return an error. `EXPLAIN` compiles the DSL without reading the
input document. Input documents are bounded at 32 MiB and DSL/config files at
1 MiB. Results use the selected output formatter. Provider parsing uses the
separate `PARSE WITH '<model reference or numeric ID>' FILE/URL ...` form.
