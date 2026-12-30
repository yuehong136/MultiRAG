# MultiRAG Sandbox

A pluggable code execution backend for MultiRAG. Container isolation applies to
the self-managed provider. Local and SSH execution run as trusted host accounts.

## 🔧 Features

- ✅ **Seamless MultiRAG Integration** — Out-of-the-box compatibility with the `code` component.
- 🔐 **High Security** — Leverages [gVisor](https://gvisor.dev/) for syscall-level sandboxing.
- 🔧 **Customizable Sandboxing** — Easily modify `seccomp` settings as needed.
- 🧩 **Pluggable Runtime Support** — Easily extend to support any programming language.
- ⚙️ **Developer Friendly** — Get started with a single command using `Makefile`.

## Admin configuration

Open **Settings > Code execution environment** (`/settings/sandbox`) in the Web
client, then sign in using the separate administrator session when prompted.
Choose a provider, fill in runtime fields, and choose whether saving activates
it. **Test connection** executes a Python `main()` probe without changing the
saved configuration. Local configuration, activation and testing require
`SANDBOX_LOCAL_ENABLED=true` in Admin; execution also requires that flag on every
API or worker process. The page reports environment overrides and read-only
self-managed deployment defaults.

The `/api/v1/admin/sandbox/` routes use Admin JWT authorization:

- `GET providers` and `GET providers/{id}/schema` return provider availability
  and typed fields, including secret, multiline, boolean, integer and read-only metadata.
- `GET config?provider_type=id` reads a provider's saved values and runtime
  defaults. Without the query it reads the selected provider, or presents
  self-managed defaults when no selection was saved.
- `POST config` accepts `{provider_type, config, set_active}`. It validates
  fields, rejects read-only fields, and commits configuration plus selection
  atomically. `set_active=false` only saves that provider's configuration.
- `POST test` accepts `{provider_type, config}` and always destroys a created
  instance, including after a failed execution. A failed cleanup is visible.

Secret values are never returned through sandbox configuration or the generic
Admin variables reader. `configured_secrets` lists saved secret field names.
Omitting a secret retains it; an explicit empty string clears it. The Web form
clears the unused SSH authentication method when switching modes and clears
entered credentials after a successful save. Draft credentials remain only in
component memory and survive background query refreshes.

## Tenki execution

Tenki runs each Python or JavaScript invocation in a disposable cloud session.
**Test connection** also creates a billable session. Use a trusted account and
image with Python 3 or Node.js and a writable `/home/tenki` directory. Install
the optional SDK in the dedicated Admin, API and worker environments that use
Tenki. For example, with the existing locked `protobuf==5.29.6` environment,
run `uv pip install --python <dedicated-python> tenki==1.14.1 grpcio==1.73.1`.
The default install does not require the SDK.

Select **Tenki** in Admin, enter an API key and save with activation enabled.
Alternatively set `SANDBOX_PROVIDER_TYPE=tenki` and `TENKI_API_KEY`.
The default endpoint is `https://api.tenki.cloud`. A custom `TENKI_API_URL`
must be an HTTPS origin. Set it together with the key. Changing the address in
Admin requires a fresh key. No project ID is needed. Do not pass secrets as
code arguments. The code, arguments and generated files travel to the provider.

The optional `TENKI_IMAGE` selects an image. Inbound traffic stays disabled.
`TENKI_ALLOW_OUTBOUND` defaults to false. The execution timeout defaults to
30 seconds (`TENKI_TIMEOUT`, 1–600) and the maximum session lifetime to
3,600 seconds (`TENKI_MAX_LIFETIME`, 60–86,400). A shorter call timeout wins.
Zero uses the image default for `TENKI_CPU_CORES` (1–16),
`TENKI_MEMORY_MB` (256–65,536) and `TENKI_DISK_SIZE_GB` (5–100).

`TENKI_MAX_OUTPUT_BYTES` defaults to 1 MiB. Truncated output fails the run.
Use the same artifact formats as local execution. Collection rejects links,
unsafe paths, special files and incomplete downloads. Defaults allow 20 files
(`TENKI_MAX_ARTIFACTS`) of up to 10 MiB each (`TENKI_MAX_ARTIFACT_BYTES`),
with a total limit of 64 MiB. If cleanup fails, check active sessions with
the provider before retrying.

## SSH execution

SSH requires a trusted POSIX account, Python 3, and Node.js for JavaScript.
It provides encrypted transport, not isolation from the remote account's files
or network. Use password **or** private-key authentication. Private keys may be
OpenSSH/PEM contents or a readable file path on the MultiRAG server; encrypted
keys can use a passphrase. Agent/key discovery is disabled.

The provider loads system host keys and the optional server-side `known_hosts`
file, then uses `RejectPolicy`. Unknown or changed host keys and an unreadable
explicit trust store fail closed. Provision trusted keys through an independent
channel before testing the connection; there is no automatic trust-on-first-use.

The configured remote workspace root must already exist and be writable. Each
execution uses an owned `0700` directory and a zip bundle containing the current
stdlib-only process runner and structured-result protocol; the remote host does
not need the full MultiRAG installation. Python and Node results preserve null,
false and zero. The shared runner bounds output while reading, applies process
limits, rejects artifact links/special files and kills the process group on
success, failure, or timeout. Requests are limited to 8 MiB; collected artifact
content is limited to 64 MiB total in addition to per-file/count limits.

A workspace lock serializes remote execution and deletion. The remote supervisor
keeps its own deadline and cleanup if the SSH connection is lost; an unreachable
host can prevent the caller from independently confirming cleanup and is reported
as a failure. These controls do not stop intentionally hostile code running as
the same remote account from evading process limits or accessing account data.

## Provider selection and local development

The Agent **Code** component (`CodeExec`) runs Python or JavaScript through a
sandbox provider. Configure the provider in the Python API and worker processes
that execute the workflow before using the editor or single-step debug.

`SANDBOX_PROVIDER_TYPE` overrides the `sandbox.provider_type` system setting.
When neither selects a provider, CodeExec may use the existing HTTP executor.
A selected provider's invalid configuration, missing dependency, timeout or
execution error is reported through `_ERROR`; it does not retry on another
backend. Nonzero exits clear stale business and attachment outputs.

For `local`, `SANDBOX_LOCAL_*` fields override the `sandbox.local` JSON system
setting, followed by the provider defaults. For `self_managed`, `SANDBOX_HOST`,
`SANDBOX_EXECUTOR_MANAGER_PORT` (when `SANDBOX_HOST` is supplied) and
`SANDBOX_EXECUTOR_MANAGER_POOL_SIZE` override its endpoint/pool settings. An explicit environment selection can initialize
from environment/defaults when the settings DB is unavailable; malformed saved
JSON remains an error. Other provider credentials retain their existing rules.
The client compares effective persisted/environment settings on every dispatch
and caches only a successfully initialized provider for the same content.
Changes saved by the separate Admin process are therefore visible to API and
worker processes on their next call. In-flight executions retain their provider.
`reload_provider()` also invalidates the current process cache. The local opt-in
flag is included in cache validation; disabling it blocks the next execution.

Local execution requires a POSIX host, Python and (for JavaScript) Node.js. It is
**not a security sandbox**: code can access the runtime account's files and
network, spawn processes or evade resource limits. Enable it only for trusted
code under a low-privilege account. It is never selected or enabled by default.
The Docker manager does not need to run for this provider. Example environment
for a dedicated development process:

```sh
export SANDBOX_ENABLED=1
export SANDBOX_PROVIDER_TYPE=local
export SANDBOX_LOCAL_ENABLED=true
export SANDBOX_LOCAL_PYTHON_BIN=python3
export SANDBOX_LOCAL_NODE_BIN=node
export SANDBOX_LOCAL_WORK_DIR=/tmp/multirag-codeexec
```

The Admin schema lists all runtime limits and the read-only local enable flag.
To limit native math threads when NumPy/OpenBLAS reports `pthread_create failed`,
set `OPENBLAS_NUM_THREADS`, `OMP_NUM_THREADS`, `MKL_NUM_THREADS`,
`NUMEXPR_NUM_THREADS`, `BLIS_NUM_THREADS` and `VECLIB_MAXIMUM_THREADS` to `1` in
the execution process environment. Only these six optional controls are
forwarded alongside the small environment below; unset controls remain unset.
Install extra Python packages into the interpreter selected by
`SANDBOX_LOCAL_PYTHON_BIN`, not the executor-manager environment.


Defaults: timeout 30 seconds, memory 512 MiB, combined stdout/stderr 1 MiB,
20 artifacts, 10 MiB per artifact, and 64 MiB total artifact content. Requested timeout is capped by the
provider timeout. Output is bounded while reading; timeout, output overflow and
normal completion kill the execution process group. A fresh interpreter applies
CPU, file-size and descriptor limits before starting user code, avoiding
`preexec_fn` in the threaded server. Python address-space limits apply on Linux;
macOS does not enforce that memory cap. Node uses `--max-old-space-size`, which
limits its managed heap, not total process memory. These are resource controls,
not isolation guarantees.

Each instance gets its own `0700` temporary directory. The child receives a
small environment (HOME/TMPDIR point there, PATH, Agg plotting backend and BLAS
thread controls); application credentials are not forwarded. Scripts and files
are removed when the client destroys the instance, including after failure.
Only regular files below `artifacts/` are collected, with count/size limits;
symlinks, hardlinks and special files are rejected, including replacement of
the artifact root. Supported suffixes: CSV, HTML, JPEG/JPG, JSON, PDF, PNG, SVG.
Existing upload-time ownership bindings and REST download checks still apply.

Both local and Aliyun use the shared result protocol: Python calls
`main(**arguments)` and JavaScript awaits `main(arguments)` (also supporting
`module.exports.main`). Return JSON values, including `false` and `null`;
JavaScript `undefined`, exceptions and nonserializable values are failures.
Structured return values are separate from stdout logs and artifacts.

## Code output and chart attachments

In the Agent editor, select a **Code** node and configure **Return value**.
The node exposes exactly one business output: give it a nonempty name, such as
`result`, and select the type returned by `main()`. Names cannot contain dots
or use reserved system keys such as `content`, `actual_type`, `raw_result`,
`attachments` or `_ERROR`.

The **Output contract** section separates **Business output** from **System
outputs**. Use the business value for downstream calculations; the runtime
populates the system fields automatically:

| Output | Meaning |
| --- | --- |
| Your business name, e.g. `result` | The complete value returned by `main()`, validated against the selected type. Object keys do not become separate node outputs. |
| `content` | A text representation of the return value, followed by attachment content when available. Objects and arrays are formatted as JSON. |
| `actual_type` | The inferred return type, such as `String`, `Number`, `Boolean`, `Object` or `Array<Number>`. |
| `raw_result` | The returned value retained for inspection, including when the declared type does not match. |
| `attachments` | A list of Markdown image or download links for artifacts that were collected and uploaded. It is empty when no artifacts are available. |
| `_ERROR` | Execution or output-contract error details. Check this field before treating a run as successful. |

### Generate a chart

Select **Python**, set the return name to `result` and its type to **Object**,
and use the following script with no input arguments. The selected execution
environment must have `matplotlib` installed; package installation depends on
the provider, as described above.

```python
def main() -> dict[str, str]:
    from pathlib import Path

    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    artifacts_dir = Path("artifacts")
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    output_path = artifacts_dir / "simple_plot.png"

    fig, ax = plt.subplots(figsize=(6, 4))
    try:
        ax.plot([1, 2, 3, 4, 5], [2, 4, 6, 8, 10], marker="o")
        ax.set(title="Simple Line Chart", xlabel="X", ylabel="Y")
        ax.grid(True)
        fig.tight_layout()
        fig.savefig(output_path)
    finally:
        plt.close(fig)

    return {
        "message": "Plot generated",
        "file_path": str(output_path),
    }
```

Run the node's single-step test and inspect the **Code run inspector**:

- **Business output value** contains the entire object with `message` and
  `file_path`. The actual type is `Object`.
- **Attachments** lists `simple_plot.png` after artifact collection and upload
  succeed. The returned `file_path` is a sandbox-relative path; use the generated
  attachment link to retrieve the file. Returning a path alone does not create
  an attachment: the script must write the file below `artifacts/`.
- **Content** contains the formatted object and the attachment text or parsing
  fallback. Use this field when a downstream node needs one text value.
- **Raw result**, **System outputs** and **Raw component output** provide the
  corresponding values for troubleshooting. Artifact downloads require the
  caller's existing access to the run or session.

If the script returns an object while **Return value** expects `String`, the
run reports a return-type mismatch and leaves the business output unset
(`null`). Inspect `raw_result`, `actual_type` and `_ERROR`, then correct the
script or declared type. A retained raw value or attachment is not evidence
that the business contract succeeded.

## 🏗 Architecture

<p align="center">
  <img src="asserts/code_executor_manager.svg" width="520" alt="Architecture Diagram">
</p>

## 🚀 Quick Start

Commands in the following container quickstart run from `agent/sandbox/`
(relative to the repository root). These prerequisites apply to `self_managed`;
the `local` development provider does not require Docker or gVisor.

### 📋 Prerequisites

#### Required

- Linux distro compatible with gVisor
- [gVisor](https://gvisor.dev/docs/user_guide/install/)
- Docker >= `25.0` (API 1.44+) — executor manager now bundles Docker CLI `29.1.0` to match newer daemons.
- Docker Compose >= `v2.26.1` like [MultiRAG](https://github.com/yuehong136/MultiRAG)
- [uv](https://docs.astral.sh/uv/) as package and project manager

#### Optional (Recommended)

- [GNU Make](https://www.gnu.org/software/make/) for simplified CLI management

---

> ⚠️ **New Docker CLI requirement**
>
> If you see `client version 1.43 is too old. Minimum supported API version is 1.44`, pull the latest `infiniflow/sandbox-executor-manager:latest` (rebuilt with Docker CLI `29.1.0`) or rebuild it in `./executor_manager`. Older images shipped Docker 24.x, which cannot talk to newer Docker daemons.

### 🐳 Build Docker Base Images

We use isolated base images for secure containerized execution:

```bash
# Build base images manually
docker build -t sandbox-base-python:latest ./sandbox_base_image/python
docker build -t sandbox-base-nodejs:latest ./sandbox_base_image/nodejs

# OR use Makefile
make build
```

Then, build the executor manager image:

```bash
docker build -t sandbox-executor-manager:latest ./executor_manager
```

To use the published Python image, tag it with the name used by standalone Compose:

```bash
docker pull infiniflow/sandbox-base-python:latest
docker tag infiniflow/sandbox-base-python:latest sandbox-base-python:latest
```

> ⚠️ **Build the Node.js image yourself**
>
> The Dockerfile behind the published `infiniflow/sandbox-base-nodejs` image stayed on Node.js 24.13
> until RAGFlow removed it on 2026-09-29. Node.js fixed the Brotli decoder flaw CVE-2026-111497 in
> 24.22.1, and axios decodes Brotli responses by default, so do not use the published image.
> For the main Docker Compose deployment, build the image on the executor's Docker host, set
> `SANDBOX_BASE_NODEJS_IMAGE=sandbox-base-nodejs:latest` in `docker/.env`, and recreate
> `sandbox-executor-manager`. It replaces its runner containers when it starts.

The main Docker Compose deployment instead reads the image names from
`docker/.env`; keep `SANDBOX_BASE_PYTHON_IMAGE` and `SANDBOX_BASE_NODEJS_IMAGE`
aligned with the images available on that Docker host.

All three Dockerfiles default to `NEED_MIRROR=1`, using the Tsinghua apt/Python
mirrors and the npm mirror where applicable. To use the upstream Debian, PyPI
and npm registries instead, pass `--build-arg NEED_MIRROR=0` to each manual build:

```bash
docker build --build-arg NEED_MIRROR=0 -t sandbox-base-python:latest ./sandbox_base_image/python
docker build --build-arg NEED_MIRROR=0 -t sandbox-base-nodejs:latest ./sandbox_base_image/nodejs
docker build --build-arg NEED_MIRROR=0 -t sandbox-executor-manager:latest ./executor_manager
```

---

### 📦 Running with MultiRAG

Choose the provider for the Python backend, using the environment example in
[`docker/.env`](../../docker/.env):

- `self_managed`: set `SANDBOX_PROVIDER_TYPE=self_managed`, configure
  `SANDBOX_HOST` and `SANDBOX_EXECUTOR_MANAGER_PORT`, and include `sandbox` in
  `COMPOSE_PROFILES` when the main Compose deployment manages the executor.
  gVisor and runtime base images are required on the executor's Docker host.
- `local`: set `SANDBOX_PROVIDER_TYPE=local` and `SANDBOX_LOCAL_ENABLED=true`,
  then configure the interpreter, working directory and limits above. The
  `sandbox` Compose profile is unnecessary. Inside a backend container, local
  code executes in that container under its runtime account.

For a host-run backend, export the variables in both the API and task-worker
process environments and use `uv run python -m api.multirag_server` and
`uv run python -m core.svr.task_executor` from the repository root (see
[service setup](../../docs/development.md#服务与运行)). Editing `docker/.env`
alone does not export values into a host process. With Compose, that file is
loaded into the main backend services by `env_file`.

`SANDBOX_ENABLED=1` enables the legacy `settings.SANDBOX_HOST` facade used by
HTTP fallback; it is not the opt-in gate for the explicit local provider.
`SANDBOX_ARTIFACT_BUCKET` and `SANDBOX_ARTIFACT_EXPIRE_DAYS` configure generated
file storage. Keep the backend's storage and Redis services configured: artifact
URLs are bound to the server-derived owner, run and optional Agent session.
The self-managed executor defaults to `http://sandbox-executor-manager:9385`,
the service address resolved by Compose. If the executor publishes a port on
the same host as a development backend, set `SANDBOX_HOST=127.0.0.1` and
`SANDBOX_EXECUTOR_MANAGER_PORT=9385` for the Python provider, adjusting the
port to the actual published value. The Go provider reads
`SANDBOX_EXECUTOR_MANAGER_URL=http://127.0.0.1:9385`. In a backend container,
loopback refers to that container. Use the Compose service address there.

#### Check the Code component

1. Add a Code node and select Python. Define `main()` and one business output
   whose type matches the returned JSON value. `attachments` is a reserved
   system output and must not be used as a business output name.
2. To generate a file, create `artifacts/` inside the execution directory:

   ```python
   from pathlib import Path

   def main() -> str:
       Path("artifacts").mkdir(exist_ok=True)
       Path("artifacts/report.csv").write_text("name,value\nexample,1\n")
       return "Report ready"
   ```

3. Run single-step debug. Check the business result and the attachments section;
   `attachments` contains Markdown image/download links that can also be
   referenced by downstream nodes. Downloading requires the same authenticated
   owner and matching run/session binding. A successful run with no files clears
   attachments, and an execution failure clears previous result/file outputs.

These setup instructions do not start, restart or upgrade an existing service.
Apply deployment changes through the [deployment procedure](../../docker/README.md).

---

### 🧭 Running Standalone

#### Manual Setup

1. Initialize environment:

   ```bash
   cp .env.example .env
   ```

2. Launch:

   ```bash
   docker compose -f docker-compose.yml up
   ```

3. Test:

   ```bash
   source .venv/bin/activate
   export PYTHONPATH=$(pwd)
   uv pip install -r executor_manager/requirements.txt
   uv run tests/sandbox_security_tests_full.py
   ```

#### With Make

```bash
make          # setup + build + launch + test
```

---

### 📈 Monitoring

```bash
docker logs -f sandbox-executor-manager  # Manual
make logs                                 # With Make
```

---

### 🧰 Makefile Toolbox

| Command           | Description                                      |
|-------------------|--------------------------------------------------|
| `make`            | Setup, build, launch and test all at once        |
| `make setup`      | Initialize environment and install uv            |
| `make ensure_env` | Auto-create `.env` if missing                    |
| `make ensure_uv`  | Install `uv` package manager if missing          |
| `make build`      | Build all Docker base images                     |
| `make start`      | Start services with safe env loading and testing |
| `make stop`       | Gracefully stop all services                     |
| `make restart`    | Shortcut for `stop` + `start`                    |
| `make test`       | Run full test suite                              |
| `make logs`       | Stream container logs                            |
| `make clean`      | Stop and remove orphan containers and volumes    |

---

## 🔐 Security

The MultiRAG sandbox is designed to balance security and usability, offering solid protection without compromising developer experience.

### ✅ gVisor Isolation

At its core, we use [gVisor](https://gvisor.dev/docs/architecture_guide/security/), a user-space kernel, to isolate code execution from the host system. gVisor intercepts and restricts syscalls, offering robust protection against container escapes and privilege escalations.

### 🔒 Optional seccomp Support (Advanced)

For users who need **zero-trust-level syscall control**, we support an additional `seccomp` profile. This feature restricts containers to only a predefined set of system calls, as specified in `executor_manager/seccomp-profile-default.json`.

> ⚠️ This feature is **disabled by default** to maintain compatibility and usability. Enabling it may cause compatibility issues with some dependencies.

#### To enable seccomp

1. Edit your `.env` file:

   ```dotenv
   SANDBOX_ENABLE_SECCOMP=true
   ```

2. Customize allowed syscalls in:

   ```
   executor_manager/seccomp-profile-default.json
   ```

   This profile is passed to the container with:

   ```bash
   --security-opt seccomp=/app/seccomp-profile-default.json
   ```

### 🧠 Python Code AST Inspection

In addition to sandboxing, Python code is **statically analyzed via AST (Abstract Syntax Tree)** before execution. Potentially malicious code (e.g. file operations, subprocess calls, etc.) is rejected early, providing an extra layer of protection.

---

This security model strikes a balance between **robust isolation** and **developer usability**. While `seccomp` can be highly restrictive, our default setup aims to keep things usable for most developers — no obscure crashes or cryptic setup required.

## 📦 Add Extra Dependencies for Supported Languages

Currently, the following languages are officially supported:

| Language | Priority |
|----------|----------|
| Python   | High     |
| Node.js  | Medium   |

### 🐍 Python

Pre-installed packages: `requests`, `numpy`, `pandas`, `matplotlib`.

> `matplotlib` uses the `Agg` (non-interactive) backend by default in the sandbox (`MPLBACKEND=Agg`). No display server is available, so always save figures to files (e.g. `fig.savefig("artifacts/chart.png")`) rather than calling `plt.show()`.
>
> Tip: if Chinese text renders as missing boxes/squares in `matplotlib`, install Debian package `fonts-noto-cjk` in your custom image. We do not preinstall it by default to keep the base image smaller. The sandbox base image ships a `matplotlibrc` that already lists common CJK fonts in the `font.sans-serif` fallback chain, so no code-level font configuration is needed — just install the font package and rebuild the image.
>
> Example:
>
> ```dockerfile
> RUN apt-get update && apt-get install -y --no-install-recommends fonts-noto-cjk && rm -rf /var/lib/apt/lists/*
> ```
To add more dependencies, edit:

```bash
sandbox_base_image/python/requirements.txt
```

Add any additional packages you need, one per line (just like a normal pip requirements file).

### 🟨 Node.js

To add Node.js dependencies:

1. Navigate to the Node.js base image directory:

   ```bash
   cd sandbox_base_image/nodejs
   ```

2. Use `npm` to install the desired packages. For example:

   ```bash
   npm install lodash
   ```

3. The dependencies will be saved to `package.json` and `package-lock.json`, and included in the Docker image when rebuilt.

---


## Usage

### 🐍 A Python example

```python
def main(arg1: str, arg2: str) -> str:
    return f"result: {arg1 + arg2}"
```

### 🟨 JavaScript examples

A simple sync function

```javascript
function main({arg1, arg2}) {
  return arg1+arg2
}
```

Async funcion with aioxs

```javascript
const axios = require('axios');
async function main() {
  try {
    const response = await axios.get('https://github.com/yuehong136/MultiRAG');
    return 'Body:' + response.data;
  } catch (error) {
    return 'Error:' + error.message;
  }
}
```

---

## 📋 FAQ

### ❓Sandbox Not Working?

Follow this checklist to troubleshoot:

- [ ] **Is your machine compatible with gVisor?**

  Ensure that your system supports gVisor. Refer to the [gVisor installation guide](https://gvisor.dev/docs/user_guide/install/).

- [ ] **Is gVisor properly installed?**

  **Common error:**

  `HTTPConnectionPool(host='sandbox-executor-manager', port=9385): Read timed out.`

  Cause: `runsc` is an unknown or invalid Docker runtime.
  **Fix:**

  - Install gVisor

  - Restart Docker

  - Test with:

    ```bash
    docker run --rm --runtime=runsc hello-world
    ```

- [ ] **Is `sandbox-executor-manager` mapped in `/etc/hosts`?**

  **Common error:**

  `HTTPConnectionPool(host='none', port=9385): Max retries exceeded.`

  **Fix:**

  Add the following entry to `/etc/hosts`:

  ```text
  127.0.0.1 es01 infinity mysql minio redis sandbox-executor-manager
  ```

- [ ] **Are you running the latest executor manager image?**

  **Common error:**

  `docker: Error response from daemon: client version 1.43 is too old. Minimum supported API version is 1.44`

  **Fix:**

  Pull the refreshed image that bundles Docker CLI `29.1.0`, or rebuild it in `./executor_manager`:

  ```bash
  docker pull infiniflow/sandbox-executor-manager:latest
  # or
  docker build -t sandbox-executor-manager:latest ./executor_manager
  ```

- [ ] **Have you enabled sandbox-related configurations in MultiRAG?**

  Double-check that all sandbox settings are correctly enabled in your MultiRAG configuration.

- [ ] **Have you pulled the required base images for the runners?**

  **Common error:**

  `HTTPConnectionPool(host='sandbox-executor-manager', port=9385): Read timed out.`

  Cause: no runner was started.

  **Fix:**

  Pull or build the necessary base images (see [Build Docker Base Images](#-build-docker-base-images)):

  ```bash
  docker pull infiniflow/sandbox-base-python:latest
  docker build -t sandbox-base-nodejs:latest ./sandbox_base_image/nodejs
  ```

- [ ] **Did you restart the service after making changes?**

  Any changes to configuration or environment require a full service restart to take effect.


### ❓Container pool is busy?

All available runners are currently in use, executing tasks/running code. Please try again shortly, or consider increasing the pool size in the configuration to improve availability and reduce wait times.

## 🤝 Contribution

Contributions are welcome!
