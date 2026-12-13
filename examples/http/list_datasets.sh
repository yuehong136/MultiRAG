#!/usr/bin/env bash
# Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
# Licensed under the Apache License, Version 2.0.
set -euo pipefail

usage() {
    echo "Usage: $0 [--page PAGE] [--page-size SIZE] [--orderby FIELD] [--desc true|false] [--name NAME] [--id ID]"
    echo "Set MULTIRAG_API_KEY and optionally MULTIRAG_BASE_URL before running."
}

query=""
separator="?"
while (( $# )); do
    case "$1" in
        -h|--help) usage; exit 0 ;;
        --page|--page-size|--orderby|--desc|--name|--id) ;;
        *) usage >&2; exit 2 ;;
    esac
    if (( $# < 2 )) || [[ -z "$2" || "$2" == --* ]]; then
        usage >&2
        exit 2
    fi
    key="${1#--}"
    key="${key//-/_}"
    case "$key" in
        page|page_size)
            [[ "$2" =~ ^[1-9][0-9]*$ ]] || { echo "Expected a positive integer for $1" >&2; exit 2; }
            ;;
        desc)
            [[ "$2" == true || "$2" == false ]] || { echo "Expected true or false for --desc" >&2; exit 2; }
            ;;
    esac
    encoded=$(jq -rn --arg value "$2" '$value | @uri')
    query+="${separator}${key}=${encoded}"
    separator="&"
    shift 2
done

source "$(dirname "$0")/common.sh"
request GET "/datasets${query}"
