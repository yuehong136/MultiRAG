#!/usr/bin/env bash
set -e

usage() {
    cat <<USAGE
Usage: $0 [--migrate] [multirag|task_executor|ingestor|admin|data_sync|all]...

Without arguments, starts multirag and task_executor.
  multirag       Start the API (also: ragflow, server, webserver)
  task_executor  Start WS workers (default: 1, alias: ingestor)
  admin          Start the admin API
  data_sync      Start the data source sync service
  all            Start all four services
  --migrate      Create or migrate the Python database schema before launching services

API_PROXY_SCHEME selects Python (default), Go, or both (hybrid) for API and admin.
Go mode uses bin/multirag_server --api, --admin and --ingestor.
Python and hybrid modes use Python task workers. Data sync always uses Python.
RAG_DICT_PATH selects a preinstalled Go dictionary.
With no override, use ./resource or the packaged dictionary, or download to .cache/multirag-go.
USAGE
}

start_api=0
start_workers=0
start_admin=0
start_sync=0

schema_args=()

for service in "$@"; do
    case "$service" in
        multirag|ragflow|server|webserver) start_api=1 ;;
        task_executor|task-executor|taskexecutor|ingestor) start_workers=1 ;;
        admin|admin_server|admin-server) start_admin=1 ;;
        data_sync|data-sync|datasync) start_sync=1 ;;
        all) start_api=1; start_workers=1; start_admin=1; start_sync=1 ;;
        --migrate) schema_args=(--migrate) ;;
        -h|--help) usage; exit 0 ;;
        *)
            echo "Unknown service type: $service" >&2
            usage >&2
            exit 1
            ;;
    esac
done

if (( ! (start_api || start_workers || start_sync || start_admin) )); then
    start_api=1
    start_workers=1
fi

cd "$(dirname "${BASH_SOURCE[0]}")/.."
export PYTHONPATH="$PWD${PYTHONPATH:+:$PYTHONPATH}"
export NLTK_DATA="${NLTK_DATA:-$PWD/nltk_data}"
scheme="${API_PROXY_SCHEME:-python}"
if [[ "$scheme" == go && ${#schema_args[@]} -gt 0 ]]; then
    echo "For a Go-only API, use bin/multirag_server --api --migrate against its own database." >&2
    exit 2
fi

case "$scheme" in
    python|go|hybrid) ;;
    *) echo "Unknown API_PROXY_SCHEME: $scheme" >&2; exit 2 ;;
esac
if [[ "$scheme" != python ]]; then
    if (( start_api )) && [[ ! -x bin/multirag_server ]]; then
        echo "Go API binary missing: bin/multirag_server" >&2
        exit 1
    fi
    if [[ "$scheme" == go ]] && (( start_workers )) && [[ ! -x bin/multirag_server ]]; then
        echo "Go ingestor binary missing: bin/multirag_server" >&2
        exit 1
    fi
    if (( start_admin )) && [[ ! -x bin/multirag_server ]]; then
        echo "Go admin binary missing: bin/multirag_server" >&2
        exit 1
    fi
fi
workers=${WS:-1}
if [[ "$workers" =~ ^[0-9]+$ ]] && (( 10#$workers > 0 )); then
    workers=$((10#$workers))
else
    workers=1
fi

pids=()

resource_stage=
private_dictionary=

# Give each background job a process group so TERM reaches subprocesses too.
set -m
cleanup() {
    local job
    trap '' TERM INT HUP
    for job in $(jobs -p); do
        kill -TERM -- "-$job" 2>/dev/null || true
    done
    wait 2>/dev/null || true
    if [[ -n "$resource_stage" ]]; then
        rm -rf -- "$resource_stage"
    fi
    if [[ -n "$private_dictionary" ]]; then
        rm -rf -- "$private_dictionary"
    fi
}

trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

dictionary_ready() {
    local path=$1 file part
    for file in rag/huqie.txt rag/pos-id.def opencc/zht2zhs.ini \
        opencc/trad_to_simp_characters.ocd opencc/trad_to_simp_phrases.ocd; do
        [[ -f "$path/$file" && -r "$path/$file" && -s "$path/$file" ]] || return 1
    done
    for part in adj adv noun verb; do
        for file in "index.$part" "data.$part" "$part.exc"; do
            [[ -f "$path/wordnet/$file" && -r "$path/wordnet/$file" && -s "$path/wordnet/$file" ]] || return 1
        done
    done
}

prepare_for_go() {
    local path=${RAG_DICT_PATH:-}
    local cache_dir="$PWD/.cache/multirag-go"
    local cached="$cache_dir/resource"
    local repository=https://github.com/infiniflow/resource.git
    if [[ -n "$path" ]]; then
        if ! dictionary_ready "$path"; then
            echo "Incomplete Go dictionary: $path (RAG_DICT_PATH)" >&2
            return 1
        fi
    elif dictionary_ready "$PWD/resource"; then
        path="$PWD/resource"
    elif dictionary_ready /usr/share/infinity/resource; then
        path=/usr/share/infinity/resource
    elif dictionary_ready "$cached"; then
        path="$cached"
    else
        if [[ "${NEED_MIRROR:-0}" == 1 ]]; then
            repository=https://gitee.com/infiniflow/resource
        fi
        mkdir -p -- "$cache_dir"
        resource_stage=$(mktemp -d "$cache_dir/.prepare.XXXXXXXX")
        path="$resource_stage/resource"
        git clone --depth 1 --single-branch "$repository" "$path" &
        wait "$!"
        if ! dictionary_ready "$path"; then
            echo "Downloaded Go dictionary is incomplete: $repository" >&2
            return 1
        fi

        rm -rf -- "$path/.git"
        # Publish only a complete directory, without replacing a concurrent winner.
        if [[ ! -e "$cached" && ! -L "$cached" ]]; then
            mv -n -- "$path" "$cache_dir" || [[ -e "$cached" || -L "$cached" ]] || return 1
        fi
        if dictionary_ready "$cached"; then
            path="$cached"
            rm -rf -- "$resource_stage"
            resource_stage=
        fi
    fi

    # The native analyzer writes a trie when missing. Keep those writes private
    # when another launcher may be using the same installed dictionary.
    if [[ ! -f "$path/rag/huqie.trie" || ! -r "$path/rag/huqie.trie" || ! -s "$path/rag/huqie.trie" ]]; then
        private_dictionary=$(mktemp -d "${TMPDIR:-/tmp}/multirag-dictionary.XXXXXXXX")
        cp -RL -- "$path/rag" "$path/opencc" "$path/wordnet" "$private_dictionary" &
        wait "$!"
        rm -f -- "$private_dictionary/rag/huqie.trie"
        path="$private_dictionary"
    fi
    export RAG_DICT_PATH="$path"
}

run_service() {
    set +m
    local label=$1 child= attempt exit_code
    shift
    # The launcher signals the whole process group. Reap the active child.
    trap 'if [[ -n "$child" ]]; then wait "$child" 2>/dev/null || true; fi; exit 0' TERM

    for ((attempt = 1; attempt <= 5; attempt++)); do
        echo "Starting $label (attempt $attempt/5)"
        "$@" &
        child=$!
        exit_code=0
        wait "$child" || exit_code=$?
        child=
        if (( exit_code == 0 )); then
            return 0
        fi

        echo "$label exited with status $exit_code" >&2
        if (( attempt < 5 )); then
            sleep 2 &
            child=$!
            wait "$child"
            child=
        fi
    done
    return "$exit_code"
}

if { [[ "$scheme" != python ]] && (( start_api || start_admin )); } || { [[ "$scheme" == go ]] && (( start_workers )); }; then
    prepare_for_go
fi

if [[ "$scheme" != go ]] || (( start_sync )); then
    python=$(uv run --no-sync python -c 'import sys; print(sys.executable)')
    # Admin and workers must not start against a stale or empty schema.
    "$python" -m api.db.schema_bootstrap "${schema_args[@]}" &
    pids=("$!")
    wait "${pids[0]}"
    pids=()
fi

if (( start_api )) && [[ "$scheme" != go ]]; then
    run_service "API" "$python" -m api.multirag_server &
    pids+=("$!")
fi

if (( start_api )) && [[ "$scheme" != python ]]; then
    run_service "Go API" bin/multirag_server --api &
    pids+=("$!")
fi

if (( start_workers )); then
    for ((worker = 0; worker < workers; worker++)); do
        if [[ "$scheme" == go ]]; then
            run_service "Go ingestor $worker" bin/multirag_server --ingestor &
        else
            run_service "worker $worker" "$python" -m core.svr.task_executor -i "$worker" &
        fi
        pids+=("$!")
    done
fi

if (( start_admin )) && [[ "$scheme" != go ]]; then
    run_service "admin API" "$python" admin/server/admin_server.py &
    pids+=("$!")
fi

if (( start_admin )) && [[ "$scheme" != python ]]; then
    run_service "Go admin API" bin/multirag_server --admin &
    pids+=("$!")
fi

if (( start_sync )); then
    run_service "data sync" "$python" -m core.svr.sync_data_source &
    pids+=("$!")
fi

# Poll all jobs so failure of any service stops a multi-service launch.
# macOS ships a Bash version without wait -n.
while (( ${#pids[@]} )); do
    for index in "${!pids[@]}"; do
        pid=${pids[$index]}
        if ! kill -0 "$pid" 2>/dev/null; then
            unset 'pids[index]'
            wait "$pid"
        fi
    done
    if (( ${#pids[@]} )); then
        sleep 0.2
    fi
done
