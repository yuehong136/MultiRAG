#!/bin/sh
#
#  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
#
#  Licensed under the Apache License, Version 2.0 (the "License");
#  you may not use this file except in compliance with the License.
#  You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.
#

set -eu

INSTALL_DIR="${INSTALL_DIR:-/usr/local/bin}"
GITHUB_REPO="${GITHUB_REPO:-yuehong136/MultiRAG}"
CLI_NAME="${CLI_NAME:-multirag_cli}"
VERSION="${VERSION:-latest}"

error() {
    printf '[ERROR] %s\n' "$1" >&2
    exit 1
}

run_as_root() {
    if ! "$@"; then
        command -v sudo >/dev/null 2>&1 || error "Cannot write to $INSTALL_DIR. Set INSTALL_DIR to a writable directory."
        sudo "$@"
    fi
}

detect_platform() {
    case "$(uname -s)" in
        Linux) OS=linux ;;
        Darwin) OS=darwin ;;
        *) error "Unsupported OS. Use install.ps1 on Windows." ;;
    esac
    case "$(uname -m)" in
        x86_64|amd64) ARCH=amd64 ;;
        aarch64|arm64) ARCH=arm64 ;;
        *) error "Unsupported architecture: $(uname -m)" ;;
    esac
}

resolve_version() {
    if [ "$VERSION" = latest ]; then
        response="$(curl --fail --silent --show-error --location --max-time 30 \
            "https://api.github.com/repos/${GITHUB_REPO}/releases/latest")"
        VERSION="$(printf '%s\n' "$response" | sed -n 's/.*"tag_name":[[:space:]]*"\([^"]*\)".*/\1/p' | head -n 1)"
    fi
    case "$VERSION" in
        ''|[!a-zA-Z0-9]*|*[!a-zA-Z0-9.-]*) error "Invalid release tag: $VERSION" ;;
    esac
}

build_urls() {
    FILENAME="${CLI_NAME}-${VERSION}-${OS}-${ARCH}"
    RELEASE_BASE_URL="https://github.com/${GITHUB_REPO}/releases/download/${VERSION}"
}

download_file() {
    curl --fail --silent --show-error --location --max-time 120 "$1" --output "$2"
}

sha256_file() {
    if command -v sha256sum >/dev/null 2>&1; then
        digest="$(sha256sum "$1")" || return
    elif command -v shasum >/dev/null 2>&1; then
        digest="$(shasum -a 256 "$1")" || return
    else
        error "sha256sum or shasum is required to verify the download"
    fi
    printf '%s\n' "${digest%% *}"
}

verify_checksum() {
    expected="$(awk -v f="$FILENAME" '$2 == f {print tolower($1); count++} END {if (count != 1) exit 1}' "$2")" \
        || error "Expected one checksum for $FILENAME in SHA256SUMS"
    actual="$(sha256_file "$1")"
    [ "$actual" = "$expected" ] || error "Checksum verification failed for $FILENAME"
    printf 'Verified SHA-256 for %s\n' "$FILENAME"
}

install_cli() {
    run_as_root mkdir -p "$INSTALL_DIR"
    run_as_root install -m 755 "$1" "${INSTALL_DIR}/${CLI_NAME}"
}

verify_installation() {
    if ! reported_version="$("$1" --version)"; then
        error "Downloaded CLI could not run on this system"
    fi
    case "$reported_version" in
        "$CLI_NAME $VERSION ("*")") printf '%s\n' "$reported_version" ;;
        *) error "Downloaded CLI reported an unexpected version: $reported_version" ;;
    esac
}

print_path_notice() {
    case ":$PATH:" in
        *":$INSTALL_DIR:"*) ;;
        *) printf 'Add %s to PATH to run %s by name.\n' "$INSTALL_DIR" "$CLI_NAME" ;;
    esac
}

main() {
    command -v curl >/dev/null 2>&1 || error "curl is required"
    case "$CLI_NAME" in
        ''|*[!a-zA-Z0-9_-]*) error "Invalid CLI name: $CLI_NAME" ;;
    esac
    case "$INSTALL_DIR" in
        /*) ;;
        *) INSTALL_DIR="$PWD/$INSTALL_DIR" ;;
    esac
    detect_platform
    resolve_version
    build_urls

    temp_dir="$(mktemp -d)"
    trap 'rm -rf "$temp_dir"' EXIT
    trap 'exit 1' HUP INT TERM
    binary_file="$temp_dir/$CLI_NAME"
    sums_file="$temp_dir/SHA256SUMS"
    download_file "$RELEASE_BASE_URL/$FILENAME" "$binary_file"
    download_file "$RELEASE_BASE_URL/SHA256SUMS" "$sums_file"
    verify_checksum "$binary_file" "$sums_file"
    chmod 755 "$binary_file"
    verify_installation "$binary_file"
    install_cli "$binary_file"
    printf 'Installed %s\n' "${INSTALL_DIR}/${CLI_NAME}"
    print_path_notice
}

main "$@"
