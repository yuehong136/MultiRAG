#!/bin/bash
set -e

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

# Get script directory
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$SCRIPT_DIR"

# Build directories
CPP_DIR="$PROJECT_ROOT/internal/binding/cpp"
BUILD_DIR="$CPP_DIR/cmake-build-release"
MULTIRAG_SERVER_BINARY="$PROJECT_ROOT/bin/multirag_server"
MULTIRAG_CLI_BINARY="$PROJECT_ROOT/bin/multirag-cli"
STRIP_SYMBOLS=""

echo -e "${GREEN}=== MultiRAG Go Server Build Script ===${NC}"

# Function to print section headers
print_section() {
    echo -e "\n${YELLOW}>>> $1${NC}"
}

check_pcre2() {
    # Darwin's CGO binding links the matching Homebrew archive directly.
    if [ "$(uname -s)" = Darwin ]; then
        case "${GOARCH:-$(uname -m)}" in
            arm64) [ -s /opt/homebrew/lib/libpcre2-8.a ] ;;
            amd64|x86_64) [ -s /usr/local/lib/libpcre2-8.a ] ;;
            *) return 1 ;;
        esac
        return
    fi
    if command -v pkg-config >/dev/null 2>&1 && pkg-config --exists libpcre2-8; then
        return 0
    fi
    local p
    for p in /usr/lib/*-linux-gnu/libpcre2-8.{a,so} /usr/{lib64,lib,local/lib}/libpcre2-8.{a,so}; do
        [ -f "$p" ] && return 0
    done
    return 1
}

# Check dependencies
check_cpp_deps() {
    print_section "Checking c++ dependencies"

    command -v cmake >/dev/null 2>&1 || { echo -e "${RED}Error: cmake is required but not installed.${NC}"; exit 1; }
    export CXX="${CXX:-clang++}"
    command -v "$CXX" >/dev/null 2>&1 || { echo -e "${RED}Error: $CXX is required but not installed.${NC}"; exit 1; }

    # Check for pcre2 library
    if check_pcre2; then
        echo "✓ pcre2 library found"
    else
        echo -e "${YELLOW}Warning: PCRE2 development library not found. You may need to install libpcre2-dev:${NC}"
        echo "  sudo apt-get install libpcre2-dev"
    fi

    echo "✓ Required tools are available"
}

check_go_deps() {
    print_section "Checking go dependencies"
    
    command -v go >/dev/null 2>&1 || { echo -e "${RED}Error: go is required but not installed.${NC}"; exit 1; }

    echo "✓ Required tools are available"
}

# Builds and tests must use the same optional parser and native libraries.
native_prefix() {
    local dep="$1"
    if [ -d "/opt/multirag-native-libs/$dep" ]; then
        printf '%s\n' "/opt/multirag-native-libs/$dep"
    else
        printf '%s\n' "$HOME/multirag-native-libs/$dep"
    fi
}

setup_pdf_static() {
    local prefix="${PDFIUM_STATIC_PREFIX:-$(native_prefix pdfium-static)}"
    local oxide="${PDF_OXIDE_PREFIX:-$(native_prefix pdf_oxide)}"
    local platform archive flags
    platform="$(go env GOOS)_$(go env GOARCH)"
    archive="$oxide/lib/$platform/libpdf_oxide.a"
    if [ ! -f "$archive" ] || [ ! -f "$prefix/lib/libpdfium.a" ]; then
        echo "pdf_native requires $archive and $prefix/lib/libpdfium.a. See ./build.sh --help for native archives." >&2
        return 1
    fi
    flags="$prefix/lib/libpdfium.a $archive"
    case "$platform" in
        linux_amd64|linux_arm64)
            if ! command -v ld.lld >/dev/null || [ ! -f "$prefix/lib/libc++.a" ] || [ ! -f "$prefix/lib/libc++abi.a" ]; then
                echo "Static Linux PDFium requires ld.lld, libc++.a and libc++abi.a" >&2
                return 1
            fi
            flags="$flags $prefix/lib/libc++.a $prefix/lib/libc++abi.a -fuse-ld=lld -lm -lpthread -ldl -lrt -lutil"
            # Each Rust archive embeds its own copy of the Rust runtime.
            case ",${MULTIRAG_GO_BUILD_TAGS// /,}," in
                *,office_oxide,*) flags="$flags -Wl,--allow-multiple-definition" ;;
            esac
            ;;
        darwin_amd64|darwin_arm64)
            flags="$flags -lc++ -framework CoreGraphics -framework CoreFoundation -framework Security -framework SystemConfiguration -liconv -lresolv"
            ;;
        *) echo "Unknown native PDF target $platform" >&2; return 1 ;;
    esac
    export CGO_LDFLAGS="${CGO_LDFLAGS:+$CGO_LDFLAGS }$flags"
}

setup_cgo_env() {
    export CGO_ENABLED=1
    export GOPROXY=${GOPROXY:-https://goproxy.cn,https://proxy.golang.org,direct}
    MULTIRAG_GO_BUILD_TAGS="${MULTIRAG_GO_BUILD_TAGS:-}"
    case ",${MULTIRAG_GO_BUILD_TAGS// /,}," in
        *,pdf_native,*) setup_pdf_static || return 1 ;;
    esac
    case ",${MULTIRAG_GO_BUILD_TAGS// /,}," in
        *,office_oxide,*) ;;
        *) return 0 ;;
    esac
    local prefix="${OFFICE_OXIDE_PREFIX:-$(native_prefix office_oxide)}"
    local library
    case "$(uname -s)" in
        Darwin) library="liboffice_oxide.a" ;;
        Linux)
            library="liboffice_oxide.a"
            if [ ! -f "$prefix/lib/$library" ]; then
                library="liboffice_oxide.so"
            fi
            ;;
        *) echo "office_oxide is not supported on this platform" >&2; return 1 ;;
    esac
    if [ -z "$prefix" ] || [ ! -f "$prefix/include/office_oxide_c/office_oxide.h" ] || [ ! -f "$prefix/lib/$library" ]; then
        echo "Set OFFICE_OXIDE_PREFIX to a prepared office_oxide 0.1.8 installation for the office_oxide build tag. See ./build.sh --help for native archives." >&2
        return 1
    fi
    local version found
    version=$(awk '$1 == "github.com/yfedoseev/office_oxide/go" { sub(/^v/, "", $2); print $2 }' "$PROJECT_ROOT/go.mod") || return 1
    # Read the whole file so pipefail cannot mistake a short reader for a
    # failed version check. Official archives contain a single version string.
    found=$(set -o pipefail; LC_ALL=C strings -a "$prefix/lib/$library" |
        LC_ALL=C awk '/^[0-9]+[.][0-9]+[.][0-9]+$/ && !seen[$0]++') || found=""
    if [[ ! "$version" =~ ^[0-9]+[.][0-9]+[.][0-9]+$ ]] || [[ "$found" != "$version" ]]; then
        echo "Expected office_oxide $version in $prefix/lib/$library. Prepare the matching native archive and set OFFICE_OXIDE_PREFIX." >&2
        return 1
    fi
    # Stamp the cgo cache key without writing into the user's library prefix.
    export CGO_CFLAGS="${CGO_CFLAGS:+$CGO_CFLAGS }-I$prefix/include/office_oxide_c -DMULTIRAG_OFFICE_OXIDE_v${version//./_}=1"
    if [ "$(uname -s)" = "Darwin" ]; then
        # Prefer a static archive over an absolute install name from a build host.
        export CGO_LDFLAGS="${CGO_LDFLAGS:+$CGO_LDFLAGS }$prefix/lib/$library -framework Security -framework CoreFoundation -liconv -lpthread -lm"
    elif [ "$library" = "liboffice_oxide.a" ]; then
        export CGO_LDFLAGS="${CGO_LDFLAGS:+$CGO_LDFLAGS }$prefix/lib/$library -lm -lpthread -ldl -lrt -lutil"
    else
        export CGO_LDFLAGS="${CGO_LDFLAGS:+$CGO_LDFLAGS }-L$prefix/lib -loffice_oxide -Wl,-rpath,$prefix/lib"
        export LD_LIBRARY_PATH="$prefix/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
    fi
}

# Build C++ static library
build_cpp() {
    print_section "Building C++ static library"
    
    mkdir -p "$BUILD_DIR"
    cd "$BUILD_DIR"
    
    echo "Running cmake..."
    cmake .. -DCMAKE_BUILD_TYPE=Release
    
    echo "Building librag_tokenizer_c_api.a..."
    cmake --build . --target rag_tokenizer_c_api --parallel
    
    if [ ! -f "$BUILD_DIR/librag_tokenizer_c_api.a" ]; then
        echo -e "${RED}Error: Failed to build C++ static library${NC}"
        exit 1
    fi
    
    echo -e "${GREEN}✓ C++ static library built successfully${NC}"
}

# Build C++ test executable
build_cpp_test() {
    print_section "Building C++ test executable"

    cmake -S "$CPP_DIR" -B "$BUILD_DIR" -DCMAKE_BUILD_TYPE=Release
    cmake --build "$BUILD_DIR" --target rag_analyzer_c_test --parallel

    if [ ! -x "$BUILD_DIR/rag_analyzer_c_test" ]; then
        echo -e "${RED}Error: Failed to build rag_analyzer_c_test${NC}"
        exit 1
    fi

    echo -e "${GREEN}✓ C++ test executable built successfully: $BUILD_DIR/rag_analyzer_c_test${NC}"
}

# The release CLI runs without the server's native libraries.
build_cli() {
    cd "$PROJECT_ROOT"
    local strip_flags=()
    if [ -n "$STRIP_SYMBOLS" ]; then
        strip_flags=(-ldflags="-s -w")
    fi
    mkdir -p "$PROJECT_ROOT/bin"
    CGO_ENABLED=0 go build "${strip_flags[@]}" -o "$MULTIRAG_CLI_BINARY" ./cmd/multirag-cli.go
    test -x "$MULTIRAG_CLI_BINARY"
}

# Build Go services and CLI
build_go() {
    print_section "Building Go services and CLI"
    
    cd "$PROJECT_ROOT"

    build_cli
    setup_cgo_env

    # Check if C++ library exists
    if [ ! -f "$BUILD_DIR/librag_tokenizer_c_api.a" ]; then
        echo -e "${RED}Error: C++ static library not found. Run with --cpp first.${NC}"
        exit 1
    fi

    if check_pcre2; then
        echo "✓ pcre2 library found"
    else
        echo -e "${RED}Error: PCRE2 development library not found. Install PCRE2 development files before building.${NC}"
        exit 1
    fi
    
    local strip_flags=()
    if [ -n "$STRIP_SYMBOLS" ]; then
        strip_flags=(-ldflags="-s -w")
    fi
    go build "${strip_flags[@]}" -tags "$MULTIRAG_GO_BUILD_TAGS" -o "$MULTIRAG_SERVER_BINARY" ./cmd/multirag_server.go

    if [ ! -f "$MULTIRAG_SERVER_BINARY" ]; then
        echo -e "${RED}Error: Failed to build MultiRAG server binary${NC}"
        exit 1
    fi

    if [ ! -f "$MULTIRAG_CLI_BINARY" ]; then
        echo -e "${RED}Error: Failed to build MultiRAG CLI binary${NC}"
        exit 1
    fi

    echo -e "${GREEN}✓ Go multirag_server built successfully: $MULTIRAG_SERVER_BINARY${NC}"
    echo -e "${GREEN}✓ Go multirag-cli built successfully: $MULTIRAG_CLI_BINARY${NC}"
}

run_go_tests() {
    local mode="$1" tags="" arg
    local MULTIRAG_GO_BUILD_TAGS="${MULTIRAG_GO_BUILD_TAGS:-}"
    shift
    case "$mode" in
        --test-integration) tags=integration ;;
        --test-e2e) tags=e2e ;;
        --test-manual) tags=manual ;;
        --test-all) tags=integration,e2e ;;
    esac
    if [ -n "$tags" ] || [ -n "${CI:-}" ]; then
        # A later -tags flag would replace the selected tier in go test.
        for arg in "$@"; do
            case "$arg" in
                -args|--args) break ;;
                -tags|--tags|-tags=*|--tags=*)
                    echo "Use MULTIRAG_GO_BUILD_TAGS for additional native tags with $mode." >&2
                    return 2 ;;
            esac
        done
    fi
    if [ -n "$tags" ]; then
        case ",${MULTIRAG_GO_BUILD_TAGS// /,}," in
            *,integration,*|*,e2e,*|*,manual,*)
                echo "Select the test tier with $mode only, not MULTIRAG_GO_BUILD_TAGS." >&2
                return 2 ;;
        esac
        MULTIRAG_GO_BUILD_TAGS="${MULTIRAG_GO_BUILD_TAGS:+$MULTIRAG_GO_BUILD_TAGS,}$tags"
        # Without native PDF support the ingestion e2e test would disappear.
        if [[ ",$tags," == *,e2e,* && ",${MULTIRAG_GO_BUILD_TAGS// /,}," != *,pdf_native,* ]]; then
            MULTIRAG_GO_BUILD_TAGS+=,pdf_native
        fi
    fi
    if [[ -n "${CI:-}" && ",${MULTIRAG_GO_BUILD_TAGS// /,}," == *,manual,* ]]; then
        echo "Manual tests are local only." >&2
        return 2
    fi
    print_section "Running Go tests"
    cd "$PROJECT_ROOT"
    setup_cgo_env

    if [ "$#" -eq 0 ]; then
        # cmd contains four independent mains. Compile its test with the
        # server entry point, then discover every other package with Go.
        go test -count=1 -tags "$MULTIRAG_GO_BUILD_TAGS" ./cmd/multirag_server.go ./cmd/multirag_server_test.go ./cmd/server_shutdown_test.go
        set -- ./internal/... ./tools/... ./tests/...
    fi
    go test -count=1 -tags "$MULTIRAG_GO_BUILD_TAGS" "$@"
}

# Clean build artifacts
clean() {
    print_section "Cleaning build artifacts"
    
    rm -rf "$BUILD_DIR"
    rm -f "$MULTIRAG_SERVER_BINARY"
    rm -f "$MULTIRAG_CLI_BINARY"

    echo -e "${GREEN}✓ Build artifacts cleaned${NC}"
}

# Run the server
run() {
    local config_path="${1:-}"
    local mode pid status=0
    local -a pids=()
    if [ ! -x "$MULTIRAG_SERVER_BINARY" ]; then
        echo "Build $MULTIRAG_SERVER_BINARY first with --all or --go" >&2
        return 1
    fi
    cd "$PROJECT_ROOT"
    cleanup_servers() {
        if (( ${#pids[@]} > 0 )); then
            kill "${pids[@]}" 2>/dev/null || true
            wait "${pids[@]}" 2>/dev/null || true
        fi
    }
    trap cleanup_servers EXIT
    trap 'cleanup_servers; trap - EXIT; exit 130' INT
    trap 'cleanup_servers; trap - EXIT; exit 143' TERM
    for mode in admin ingestor api; do
        print_section "Starting $mode"
        if [[ -n "$config_path" ]]; then
            "$MULTIRAG_SERVER_BINARY" "--$mode" --config "$config_path" &
        else
            "$MULTIRAG_SERVER_BINARY" "--$mode" &
        fi
        pids+=("$!")
    done
    while true; do
        for pid in "${pids[@]}"; do
            if ! kill -0 "$pid" 2>/dev/null; then
                wait "$pid" || status=$?
                cleanup_servers
                trap - EXIT INT TERM
                return "$status"
            fi
        done
        sleep 0.1
    done
}

# Show help
show_help() {
    cat << 'EOF'
Usage: ./build.sh [OPTIONS]

Build script for MultiRAG Go services and CLI with C++ bindings.

OPTIONS:
    --all, -a       Build everything (C++ library + Go services + CLI) [default]
    --cpp, -c       Build only C++ static library
    --cpp-test      Build the C++ analyzer test executable
    --cli           Build standalone CLI (Go only)
    --go, -g        Build Go services and CLI (requires C++ library to be built)
    --strip, -s     Strip debug symbols from Go binaries (off by default)
    --test, -t      Run the default Go suite. Forward go test flags and packages directly or after --.
    --test-integration  Include tests using live services. Some tests require paid model credentials.
    --test-e2e          Include end-to-end ingestion tests (requires native PDF support).
    --test-manual       Include slow manual tests (local only).
    --test-all          Include integration and e2e tests, excluding manual tests.
    --clean, -C     Clean all build artifacts
    --run, -r       Build and run the Go services [--config PATH]
    --help, -h      Show this help message

EXAMPLES:
    ./build.sh              # Build everything
    ./build.sh --cpp        # Build only C++ library
    ./build.sh --cpp-test   # Build the C++ analyzer test executable
    ./build.sh --cli        # Build only the portable CLI without native dependencies
    ./build.sh --go         # Build Go services and CLI
    ./build.sh --test       # Default suite with native dependencies and test services ready
    ./build.sh --test-integration -- -race ./internal/storage
    ./build.sh --test-e2e -run TestIngestorJetStreamDocument ./internal/ingestion/service
    ./build.sh --test -race -run TestWorkflow ./internal/harness/core
    ./build.sh --run --config /absolute/path/to/go.yaml  # Build and run with a private Go configuration
    ./build.sh --clean      # Clean build artifacts

DEPENDENCIES:
    - cmake >= 4.0
    - go (see go.mod and the pinned CI toolchain)
    - clang++ with C++23 support (or set CXX)
    - libpcre2-dev
    - prepare Stagehand and Linux amd64 archives with uv run python ragflow_deps/download_go_deps.py
    - optional static pdf_native: PDFIUM_STATIC_PREFIX and PDF_OXIDE_PREFIX
    - optional office_oxide 0.1.8: MULTIRAG_GO_BUILD_TAGS=office_oxide and OFFICE_OXIDE_PREFIX
EOF
}

# Main function
main() {
    local args=()
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --test|-t|--test-integration|--test-e2e|--test-manual|--test-all) args+=("$@"); break ;;
            --strip|-s) STRIP_SYMBOLS=1 ;;
            --) args+=("$@"); break ;;
            --config)
                args+=("$1")
                if [ "$#" -gt 1 ]; then
                    shift
                    args+=("$1")
                fi
                ;;
            *) args+=("$1") ;;
        esac
        shift
    done
    set -- "${args[@]}"
    case "${1:-}" in
        --cpp|-c)
            check_cpp_deps
            build_cpp
            ;;
        --cpp-test)
            check_cpp_deps
            build_cpp_test
            ;;
        --cli)
            check_go_deps
            build_cli
            ;;
        --go|-g)
            check_go_deps
            build_go
            ;;
        --test|-t|--test-integration|--test-e2e|--test-manual|--test-all)
            check_go_deps
            local mode="$1"
            shift
            if [ "${1:-}" = "--" ]; then
                shift
            fi
            run_go_tests "$mode" "$@"
            ;;
        --clean|-C)
            clean
            ;;
        --run|-r)
            local run_config=""
            if [[ $# -eq 3 && "$2" == --config && -f "$3" ]]; then
                run_config="$3"
                if [[ "$run_config" != /* ]]; then
                    run_config="$PWD/$run_config"
                fi
            elif [[ $# -ne 1 ]]; then
                echo "Usage: $0 --run [--config PATH]" >&2
                return 2
            fi
            check_cpp_deps
            check_go_deps
            build_cpp
            build_go
            run "$run_config"
            ;;
        --help|-h)
            show_help
            ;;
        --all|-a|"")
            check_cpp_deps
            check_go_deps
            build_cpp
            build_go
            echo -e "\n${GREEN}=== Build completed successfully! ===${NC}"
            ;;
        *)
            echo -e "${RED}Unknown option: $1${NC}"
            show_help
            exit 1
            ;;
    esac
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    main "$@"
fi
