# MultiRAG CLI User Command Reference

This document describes the user commands available in MultiRAG CLI. All commands must end with a semicolon (`;`).

## Command List

### ping_server

**Description**  
Tests the connection status to the server.

**Usage**  
```
PING;
```

**Parameters**  
No parameters.

**Example**  
```
multirag> PING;
```

**Display Effect**  
(Sample output will be provided by the user)

---

### Admin server probes

Run `LIVE;` to check the admin process or `HEALTH;` to see the status of its dependencies.
In single-command mode both commands work without login. An unhealthy dependency causes `HEALTH;` to print component states and report failure.

### User plans

`SHOW USERS PLAN SUMMARY;` and `SHOW USERS PLAN QUOTA 50;` require an admin login.
The quota must be an integer from 0 through 100. The community server returns HTTP 501 for both plan queries.

### Admin operation logs

After an admin login, use `LIST USER 'member@example.invalid' LOGS;` for
the last seven days. A positive integer selects a different window, as in
`LIST USER 'member@example.invalid' LOGS 30;`. The community server records
authentication events in application logs. It returns HTTP 501 for this
enterprise query and the CLI exits with an error.

### Admin token statistics

These commands require an authenticated administrator. The community server
returns HTTP 501 and the CLI reports an unsupported operation with a nonzero
exit status. An unsupported report does not mean that usage was zero.

```sql
STATS USER 'member@example.invalid' FROM '2026-10-01' TO '2026-10-31' DAY;
STATS USERS TOP 5 FROM '2026-10-01 12:00:00' TO '2026-10-31';
STATS SUMMARY;
```

- `STATS USER` requires a quoted user name. Its optional last argument is
  `HOUR` (default), `DAY`, or `MONTH`.
- `STATS USERS` requests the top 10 users by default. Supply a positive
  integer after `TOP` to request a different number.
- All three accept optional `FROM` and `TO` clauses in that order. Use UTC
  dates (`YYYY-MM-DD`) or timestamps (`YYYY-MM-DD HH:MM:SS`). A date-only
  end includes the last second of the day. The default start is midnight
  seven days ago and the default end is the current time.

### show_current_user

**Description**  
Displays information about the currently logged-in user.

**Usage**  
```
SHOW CURRENT USER;
```

**Parameters**  
No parameters.

**Example**  
```
multirag> SHOW CURRENT USER;
```

**Display Effect**  
(Sample output will be provided by the user)

---

### create_model_provider

**Description**  
Creates a `default` instance for a provider using its catalog and the supplied key.

**Usage**  
```
CREATE MODEL PROVIDER <provider_name> <provider_key>;
```

**Parameters**  
- Use the exact catalog provider name for `provider_name`.
- `provider_key`: Provider key, quoted string.

**Example**  
```
multirag> CREATE MODEL PROVIDER 'OpenAI' 'example-api-key';
```

**Display Effect**  
(Sample output will be provided by the user)

---

### drop_model_provider

**Description**  
Deletes a model provider and its instances and registrations when none of its models are in use.

**Usage**  
```
DROP MODEL PROVIDER <provider_name>;
```

**Parameters**  
- `provider_name`: Name of the provider to delete, quoted string.

**Example**  
```
multirag> DROP MODEL PROVIDER 'OpenAI';
```

**Display Effect**  
(Sample output will be provided by the user)

---

### set_default_llm

**Description**  
Sets the default LLM (Large Language Model).

**Usage**  
```
SET DEFAULT LLM <llm_id>;
```

**Parameters**  
- Quote the registered chat model ID shown by `LIST MODEL PROVIDERS`. Model IDs are 32 lowercase hexadecimal characters.
- All six `SET DEFAULT` commands also accept `'name@instance@provider'` or `'name@provider'` for the default instance. The server checks the owner and capability before saving the selection. Use the matching `RESET DEFAULT` command to clear it.

**Example**  
```
multirag> SET DEFAULT LLM 'a6820e6ed2354cdd8399777a40c72674';
```

**Display Effect**  
(Sample output will be provided by the user)

---

### set_default_vlm

**Description**  
Sets the default VLM (Vision Language Model).

**Usage**  
```
SET DEFAULT VLM <vlm_id>;
```

**Parameters**  
- Quote the registered vision model ID.

**Example**  
```
multirag> SET DEFAULT VLM 'd5b208a30c5a493392e98ff9a7a10577';
```

**Display Effect**  
(Sample output will be provided by the user)

---

### set_default_embedding

**Description**  
Sets the default embedding model.

**Usage**  
```
SET DEFAULT EMBEDDING <embedding_id>;
```

**Parameters**  
- Quote the registered embedding model ID.

**Example**  
```
multirag> SET DEFAULT EMBEDDING 'eb26c5a0be544af5af0dbb95e8edbae2';
```

**Display Effect**  
(Sample output will be provided by the user)

---

### set_default_reranker

**Description**  
Sets the default reranker model.

**Usage**  
```
SET DEFAULT RERANKER <reranker_id>;
```

**Parameters**  
- Quote the registered rerank model ID.

**Example**  
```
multirag> SET DEFAULT RERANKER '96d4225901ab401cb555903a9adb24ec';
```

**Display Effect**  
(Sample output will be provided by the user)

---

### set_default_asr

**Description**  
Sets the default ASR (Automatic Speech Recognition) model.

**Usage**  
```
SET DEFAULT ASR <asr_id>;
```

**Parameters**  
- Quote the registered speech-to-text model ID.

**Example**  
```
multirag> SET DEFAULT ASR 'f0ac0d4d56e148f589c77a8ddde5a6fd';
```

**Display Effect**  
(Sample output will be provided by the user)

---

### set_default_tts

**Description**  
Sets the default TTS (Text-to-Speech) model.

**Usage**  
```
SET DEFAULT TTS <tts_id>;
```

**Parameters**  
- Quote the registered text-to-speech model ID.

**Example**  
```
multirag> SET DEFAULT TTS '28f4abc0d84a4f549682386878b2d27e';
```

**Display Effect**  
(Sample output will be provided by the user)

---

### reset_default_llm

**Description**  
Resets the default LLM to system default.

**Usage**  
```
RESET DEFAULT LLM;
```

**Parameters**  
No parameters.

**Example**  
```
multirag> RESET DEFAULT LLM;
```

**Display Effect**  
(Sample output will be provided by the user)

---

### reset_default_vlm

**Description**  
Resets the default VLM to system default.

**Usage**  
```
RESET DEFAULT VLM;
```

**Parameters**  
No parameters.

**Example**  
```
multirag> RESET DEFAULT VLM;
```

**Display Effect**  
(Sample output will be provided by the user)

---

### reset_default_embedding

**Description**  
Resets the default embedding model to system default.

**Usage**  
```
RESET DEFAULT EMBEDDING;
```

**Parameters**  
No parameters.

**Example**  
```
multirag> RESET DEFAULT EMBEDDING;
```

**Display Effect**  
(Sample output will be provided by the user)

---

### reset_default_reranker

**Description**  
Resets the default reranker model to system default.

**Usage**  
```
RESET DEFAULT RERANKER;
```

**Parameters**  
No parameters.

**Example**  
```
multirag> RESET DEFAULT RERANKER;
```

**Display Effect**  
(Sample output will be provided by the user)

---

### reset_default_asr

**Description**  
Resets the default ASR model to system default.

**Usage**  
```
RESET DEFAULT ASR;
```

**Parameters**  
No parameters.

**Example**  
```
multirag> RESET DEFAULT ASR;
```

**Display Effect**  
(Sample output will be provided by the user)

---

### reset_default_tts

**Description**  
Resets the default TTS model to system default.

**Usage**  
```
RESET DEFAULT TTS;
```

**Parameters**  
No parameters.

**Example**  
```
multirag> RESET DEFAULT TTS;
```

**Display Effect**  
(Sample output will be provided by the user)

---

### create_user_dataset_with_parser

**Description**  
Creates a user dataset with the specified parser.

**Usage**  
```
CREATE DATASET <dataset_name> WITH EMBEDDING <embedding> PARSER <parser_type>;
```

**Parameters**  
- `dataset_name`: Dataset name, quoted string.
- Quote the registered embedding model ID for `embedding`.
- `parser_type`: Parser type, quoted string.

**Example**  
```
multirag> CREATE DATASET 'my_dataset' WITH EMBEDDING 'eb26c5a0be544af5af0dbb95e8edbae2' PARSER 'pdf';
```

**Display Effect**  
(Sample output will be provided by the user)

---

### create_user_dataset_with_pipeline

**Description**  
Creates a user dataset with the specified pipeline.

**Usage**  
```
CREATE DATASET <dataset_name> WITH EMBEDDING <embedding> PIPELINE <pipeline>;
```

**Parameters**  
- `dataset_name`: Dataset name, quoted string.
- Quote the registered embedding model ID for `embedding`.
- `pipeline`: Pipeline name, quoted string.

**Example**  
```
multirag> CREATE DATASET 'my_dataset' WITH EMBEDDING 'eb26c5a0be544af5af0dbb95e8edbae2' PIPELINE 'standard';
```

**Display Effect**  
(Sample output will be provided by the user)

---

### drop_user_dataset

**Description**  
Deletes a user dataset.

**Usage**  
```
DROP DATASET <dataset_name>;
```

**Parameters**  
- `dataset_name`: Name of the dataset to delete, quoted string.

**Example**  
```
multirag> DROP DATASET 'my_dataset';
```

**Display Effect**  
(Sample output will be provided by the user)

---

### list_user_datasets

**Description**  
Lists all datasets for the current user.

**Usage**  
```
LIST DATASETS;
```

**Parameters**  
No parameters.

**Example**  
```
multirag> LIST DATASETS;
```

**Display Effect**  
(Sample output will be provided by the user)

---

### list_user_dataset_files

**Description**  
Lists all files in the specified dataset.

**Usage**  
```
LIST FILES OF DATASET <dataset_name>;
```

**Parameters**  
- `dataset_name`: Dataset name, quoted string.

**Example**  
```
multirag> LIST FILES OF DATASET 'my_dataset';
```

**Display Effect**  
(Sample output will be provided by the user)

---

### list_user_dataset_documents

**Description**
Lists all documents in the specified dataset, including metadata fields when present.

**Usage**
```
LIST DOCUMENTS OF DATASET <dataset_name>;
```

**Parameters**
- `dataset_name`: Dataset name, quoted string.

**Example**
```
multirag> LIST DOCUMENTS OF DATASET 'my_dataset';
```

**Display Effect**
(Sample output will be provided by the user)

---

### list_user_datasets_metadata

**Description**
Lists metadata values across one or more datasets.

**Usage**
```
LIST METADATA OF DATASETS <dataset_name>[, <dataset_name>]*;
```

**Parameters**
- `dataset_name`: Dataset name, quoted string.

**Example**
```
multirag> LIST METADATA OF DATASETS 'my_dataset', 'archive_dataset';
```

**Display Effect**
(Sample output will be provided by the user)

---

### list_user_documents_metadata_summary

**Description**
Shows metadata value counts for a dataset, optionally limited to specific documents.

**Usage**
```
LIST METADATA SUMMARY OF DATASET <dataset_name> [DOCUMENTS <doc_id>[, <doc_id>]*];
```

**Parameters**
- `dataset_name`: Dataset name, quoted string.
- `doc_id`: Optional document ID, quoted string.

**Example**
```
multirag> LIST METADATA SUMMARY OF DATASET 'my_dataset' DOCUMENTS 'doc_1', 'doc_2';
```

**Display Effect**
(Sample output will be provided by the user)

---

### list_user_agents

**Description**  
Lists all agents for the current user.

**Usage**  
```
LIST AGENTS;
```

**Parameters**  
No parameters.

**Example**  
```
multirag> LIST AGENTS;
```

**Display Effect**  
(Sample output will be provided by the user)

---

### list_user_chats

**Description**  
Lists all chat sessions for the current user.

**Usage**  
```
LIST CHATS;
```

**Parameters**  
No parameters.

**Example**  
```
multirag> LIST CHATS;
```

**Display Effect**  
(Sample output will be provided by the user)

---

### create_user_chat

**Description**  
Creates a new chat session.

**Usage**  
```
CREATE CHAT <chat_name>;
```

**Parameters**  
- `chat_name`: Chat session name, quoted string.

**Example**  
```
multirag> CREATE CHAT 'my_chat';
```

**Display Effect**  
(Sample output will be provided by the user)

---

### drop_user_chat

**Description**  
Deletes a chat session.

**Usage**  
```
DROP CHAT <chat_name>;
```

**Parameters**  
- `chat_name`: Name of the chat session to delete, quoted string.

**Example**  
```
multirag> DROP CHAT 'my_chat';
```

**Display Effect**  
(Sample output will be provided by the user)

---

### list_user_model_providers

**Description**  
Lists the current user's model registrations with provider, instance, name, ID, capabilities, and status.

**Usage**  
```
LIST MODEL PROVIDERS;
```

**Parameters**  
No parameters.

**Example**  
```
multirag> LIST MODEL PROVIDERS;
```

**Display Effect**  
(Sample output will be provided by the user)

---

### list_user_default_models

**Description**  
Lists all default model settings for the current user.

**Usage**  
```
LIST DEFAULT MODELS;
```

**Parameters**  
No parameters.

**Example**  
```
multirag> LIST DEFAULT MODELS;
```

**Display Effect**  
(Sample output will be provided by the user)

---

### import_docs_into_dataset

**Description**  
Imports documents into the specified dataset.

**Usage**  
```
IMPORT <document_list> INTO DATASET <dataset_name>;
```

**Parameters**  
- `document_list`: List of document paths, multiple paths can be separated by commas, or as a space-separated quoted string.
- `dataset_name`: Target dataset name, quoted string.

**Example**  
```
multirag> IMPORT '/path/to/doc1.pdf,/path/to/doc2.pdf' INTO DATASET 'my_dataset';
```

**Display Effect**  
(Sample output will be provided by the user)

---

### search_on_datasets

**Description**  
Searches in one or more specified datasets.

**Usage**  
```
SEARCH <question> ON DATASETS <dataset_list>;
```

**Parameters**  
- `question`: Search question, quoted string.
- `dataset_list`: List of dataset names, multiple names can be separated by commas, or as a space-separated quoted string.

**Example**  
```
multirag> SEARCH 'What is RAG?' ON DATASETS 'dataset1,dataset2';
```

**Display Effect**  
(Sample output will be provided by the user)

---

### parse_dataset_docs

**Description**  
Parses specified documents in a dataset.

**Usage**  
```
PARSE <document_names> OF DATASET <dataset_name>;
```

**Parameters**  
- `document_names`: List of document names, multiple names can be separated by commas, or as a space-separated quoted string.
- `dataset_name`: Dataset name, quoted string.

**Example**  
```
multirag> PARSE 'doc1.pdf,doc2.pdf' OF DATASET 'my_dataset';
```

**Display Effect**  
(Sample output will be provided by the user)

---

### parse_dataset_sync

**Description**  
Synchronously parses the entire dataset.

**Usage**  
```
PARSE DATASET <dataset_name> SYNC;
```

**Parameters**  
- `dataset_name`: Dataset name, quoted string.

**Example**  
```
multirag> PARSE DATASET 'my_dataset' SYNC;
```

**Display Effect**  
(Sample output will be provided by the user)

---

### parse_dataset_async

**Description**  
Asynchronously parses the entire dataset.

**Usage**  
```
PARSE DATASET <dataset_name> ASYNC;
```

**Parameters**  
- `dataset_name`: Dataset name, quoted string.

**Example**  
```
multirag> PARSE DATASET 'my_dataset' ASYNC;
```

**Display Effect**  
(Sample output will be provided by the user)

---

### benchmark

**Description**  
Performs performance benchmark testing on the specified user command.

**Usage**  
```
BENCHMARK <concurrency> <iterations> <user_command>;
```

**Parameters**  
- `concurrency`: Concurrency number, positive integer.
- `iterations`: Number of iterations, positive integer.
- `user_command`: User command to test (must be a valid user command, such as `PING;`).

**Example**  
```
multirag> BENCHMARK 5 10 PING;
```

**Display Effect**  
(Sample output will be provided by the user)

---

### create_token

**Description**  
Creates a new API token for the current logged-in user (USER mode only).

**Usage**  
```
CREATE TOKEN <token_name>;
```

**Parameters**  
- `token_name`: Token name, quoted string (1-20 characters).

**Example**  
```
multirag> CREATE TOKEN 'my-cli-key';
```

**Display Effect**  
(Sample output will be provided by the user)

---

### list_tokens

**Description**  
Lists all API tokens of the current logged-in user (USER mode only).

**Usage**  
```
LIST TOKENS;
```

**Parameters**  
- None.

**Example**  
```
multirag> LIST TOKENS;
```

**Display Effect**  
(Sample output will be provided by the user)

---

### drop_token

**Description**  
Deletes an API token of the current logged-in user by its token value (USER mode only).

**Usage**  
```
DROP TOKEN <token>;
```

**Parameters**  
- `token`: The token value to delete, quoted string.

**Example**  
```
multirag> DROP TOKEN 'multirag-xxxxxxxx';
```

**Display Effect**  
(Sample output will be provided by the user)

---

### get_chunk

**Description**  
Gets a single chunk by its ID (USER mode only).

**Usage**  
```
GET CHUNK <chunk_id>;
```

**Parameters**  
- `chunk_id`: The chunk ID, quoted string.

**Example**  
```
multirag> GET CHUNK 'a1b2c3d4';
```

**Display Effect**  
(Sample output will be provided by the user)

---

### list_chunks

**Description**  
Lists the chunks belonging to a document (USER mode only).

**Usage**  
```
LIST CHUNKS OF DOCUMENT <doc_id> [PAGE <page>] [SIZE <size>] [KEYWORDS <keywords>] [AVAILABLE <0|1>];
```

**Parameters**  
- `doc_id`: The document ID, quoted string.
- `PAGE <page>`: Optional page number (positive integer).
- `SIZE <size>`: Optional page size (positive integer).
- `KEYWORDS <keywords>`: Optional keyword filter, quoted string.
- `AVAILABLE <0|1>`: Optional available_int filter (1 = available, 0 = unavailable).

**Example**  
```
multirag> LIST CHUNKS OF DOCUMENT 'doc_123';
multirag> LIST CHUNKS OF DOCUMENT 'doc_123' PAGE 1 SIZE 20 KEYWORDS 'invoice' AVAILABLE 1;
```

**Display Effect**  
(Sample output will be provided by the user)

---

### Manage ingestion tasks

Log in as an administrator. Select up to 100 distinct task IDs from the list,
separated by spaces inside a single quoted string. Stop running tasks before
removing their records. Removing a record keeps the document and its chunks.

```text
multirag> LIST INGESTION TASKS;
multirag> STOP INGESTION TASKS 'task_1 task_2';
multirag> REMOVE INGESTION TASKS 'task_1 task_2';
```

---

**Notes**  
- All string parameters (such as names, IDs, paths) must be enclosed in single quotes (`'`) or double quotes (`"`).
- Commands must end with a semicolon (`;`).
- The prompt is `multirag>`.
