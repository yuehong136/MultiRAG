# Browser component

`Browser` drives a private Playwright Chromium context using a tenant-registered
model through OpenAI Python 3. The endpoint must support strict function tools,
required tool choice and a single call per turn. Each step
observes [Playwright AI snapshots](https://playwright.dev/python/docs/api/class-page#page-aria-snapshot-json)
and resolves only current [element references](https://playwright.dev/python/docs/api/class-page#page-get-by-ref).
The model receives limited roles, labels and visible page text. Text field values,
link targets and local paths are excluded. Page content can still be sensitive.
The model cannot run Python, JavaScript, a selector string or an arbitrary local path.
Only a successful Finish action returns content. Budget exhaustion fails explicitly. This adapter does not update LLMBundle's tenant token
accounting. Check provider support separately from model registration.

## Engine and model requirements

The [OpenAI 3 SDK](https://github.com/openai/openai-python/releases/tag/v3.74.1)
owns the model connection. The [Playwright driver](browser_runtime.py) owns the
page and enforces the action schema. A model turn can request one of Navigate,
Interact, Fill, Press, Upload, Browse, SwitchTab or Finish. Upload uses an
approved file index. Changing tabs or stepping through a long page requires a
new observation. Check the endpoint with a controlled workflow before enabling a new provider.

The registered OpenAI provider uses the [Responses API](https://developers.openai.com/api/docs/guides/migrate-to-responses)
with `store=false`. Each step sends the current snapshot and a short history of
action receipts. GPT-5 and GPT-6 use the project sampling policy, so the request
omits `temperature`. [GPT-6 Astra requires Responses for tools](https://developers.openai.com/api/docs/changelog).
Other providers need an OpenAI-compatible Chat Completions endpoint with strict
tools. The registration determines the protocol before dispatch. A failed
request never triggers a second protocol. Incomplete or multiple actions fail
before any browser operation.

Run `uv sync --locked` in the target environment and provision Chromium for
the matching Playwright version. The old browser-use agent and its SDK pin are
removed. The [browser-use 1.x migration guide](https://github.com/browser-use/browser-use/blob/main/MIGRATING.md)
describes its Python execution interface. This project keeps execution inside
typed actions so model output cannot supply executable code. Existing graph
parameters and the owner-scoped session directory stay in place. The executable
and extension settings below are operator configuration.

## Inputs and files

The node uses existing agent save, run, upload and component-debug endpoints.
Required parameters are `llm_id` and a nonempty string `prompts`. Prompts support
variable templates; component debug values override their matching references
and are recorded as the actual node inputs. `max_steps` defaults to 30 and must be a positive integer.
`headless=true`, `enable_default_extensions=false`, `chromium_sandbox=false`, and
`persist_session=true` are strict booleans. `temperature=0` is valid. The sandbox
setting must suit the deployment's browser/container security policy.

`upload_sources` is an array of variable references, persistent file IDs,
owner-bound runtime upload descriptors, or HTTP(S) URLs. A persistent file must
belong to both the execution tenant and authenticated artifact owner. Runtime
metadata is restored from the server descriptor in that owner's namespace;
client names and owner fields confer no authority. Missing, foreign and revoked
uploads fail before payload consumption. `downloaded_files` objects can be
passed to another Browser node as upload references.
For files attached to the current run, use `{sys.file_refs}`. This per-turn
array contains only runtime IDs and is cleared when the next turn has no files;
Browser restores their server descriptors before reading bytes. Existing
`{sys.files}` and Begin file outputs remain parsed text/image content and are
not raw upload references. Single-step debug accepts matching `sys.file_refs`
values through the existing component input form.

URL-sourced uploads validate all redirect targets and DNS answers, pin the
connection, disable ambient proxies/netrc, bound response bytes, check a 120 second overall fetch deadline on partial
reads (with at most the socket read timeout for a stalled peer), and sanitize
filenames after decoding. These protections apply to the upload fetcher.
General browser navigation requires deployment network egress controls and is
not isolated by this guard.

Outputs are `content` (the final response from `Finish`) and
`downloaded_files` (`[{file_id,name,size,parent_id}]`). Downloads use the actor's
root folder within the tenant, unique storage keys, an atomic SQL batch, strict
object readback and compensation on SQL/storage failure. A lost commit reply
triggers independent SQL cleanup/readback before object removal. Unconfirmed
cleanup fails explicitly; it never becomes partial success.

Every run owns a fresh browser, upload/download directories, and HTTP client. Cancellation joins outstanding file IO and closes Chromium
before removing temporary files. No user browser/profile is attached. Persistent
profiles use a hash of tenant, artifact owner, graph and node; a cross-process
file lock serializes reuse. `MULTIRAG_BROWSER_PROFILE_ROOT` selects the managed
profile root. `clear_persistent_profile()` explicitly clears that node/actor
profile while holding the lock. Ordinary node reset retains the session.
Existing owner-scoped profile paths remain stable across the engine upgrade.

Install Chromium with `uv run --no-sync playwright install chromium` or provide
`MULTIRAG_BROWSER_EXECUTABLE_PATH`. If Playwright Chromium is absent, a system Chrome
channel can serve extension-free runs. With `enable_default_extensions=true`,
set `MULTIRAG_BROWSER_EXTENSIONS` to a platform path list of trusted, unpacked
Chromium extension directories. Missing configuration fails explicitly. No
extensions are downloaded on demand. Keep profiles private and apply the
operator's retention policy to them.

## Validation

```sh
uv run --no-sync pytest tests/unit/test_browser_component.py
make integration TESTS=tests/integration/test_browser_component_files.py
# Use a private loopback model fixture and an owned profile root.
MULTIRAG_BROWSER_EXECUTABLE_PATH=/path/to/chromium \
  MULTIRAG_BROWSER_EVIDENCE=/absolute/owned/acceptance-directory \
  PYTHONPATH=. uv run --no-sync python tests/manual/browser_component_acceptance.py
```

The manual script tests real upload/download, same-actor session persistence,
cross-actor isolation, cancellation, profile deletion and process/listener
readback. Its model replies are controlled HTTP fixtures, not a live provider
acceptance. The integration test uses real isolated SQL and MinIO resources.
