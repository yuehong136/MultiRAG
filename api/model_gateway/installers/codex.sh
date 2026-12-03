#!/bin/sh
# Points Codex at the model gateway at __GATEWAY_URL__.
# It writes a provider table into Codex's config.toml, names that provider (and the model) at the top of the file,
# and keeps a copy of the file as it was.
#
#   curl -fsSL __GATEWAY_URL__/codex/install.sh | GATEWAY_API_KEY=sk-... sh
set -eu

GATEWAY_URL='__GATEWAY_URL__'
MODEL='__MODEL__'
NAME='__NAME__'
KEY="${GATEWAY_API_KEY:-}"

fail() {
  printf '%s\n' "$*" >&2
  exit 1
}

[ -n "$KEY" ] || fail "Set GATEWAY_API_KEY to your gateway key, for example:
  curl -fsSL $GATEWAY_URL/codex/install.sh | GATEWAY_API_KEY=sk-... sh"
case "$KEY" in
  *[!A-Za-z0-9._-]*) fail "GATEWAY_API_KEY holds characters a gateway key never has." ;;
esac

# The key is checked before anything is written.
if command -v curl >/dev/null 2>&1; then
  status=$(curl -s -o /dev/null -w '%{http_code}' --max-time 20 -H "Authorization: Bearer $KEY" "$GATEWAY_URL/v1/usage" 2>/dev/null) || status=000
  case "$status" in
    200) ;;
    401) fail "The gateway at $GATEWAY_URL does not accept this key." ;;
    *) printf '%s\n' "Could not check the key with $GATEWAY_URL (status $status); the configuration is written anyway." >&2 ;;
  esac
fi

DIR="${CODEX_HOME:-$HOME/.codex}"
FILE="$DIR/config.toml"
mkdir -p "$DIR"

BACKUP=""
if [ -f "$FILE" ]; then
  BACKUP="$FILE.before-gateway-$(date +%Y%m%d%H%M%S)"
  cp "$FILE" "$BACKUP"
else
  : > "$FILE"
fi

# The file is kept line for line except for what this setup owns: the provider's own table from an earlier run, and
# the keys before the first table that say which provider, profile and (when one is given) model Codex starts with.
TMP="$FILE.gateway-tmp"
awk -v model="$MODEL" '
  BEGIN {
    top = 1
    skipping = 0
    print "model_provider = \"gateway\""
    if (model != "") print "model = \"" model "\""
  }
  /^[[:space:]]*\[/ {
    top = 0
    skipping = ($0 ~ /^[[:space:]]*\[model_providers\.gateway[].]/)
  }
  skipping { next }
  top && /^[[:space:]]*(model_provider|profile)[[:space:]]*=/ { next }
  top && model != "" && /^[[:space:]]*model[[:space:]]*=/ { next }
  # Blank lines are held back until a line follows them, so none pile up at the end from one run to the next.
  /^[[:space:]]*$/ { blank++; next }
  { while (blank > 0) { print ""; blank-- } print }
' "$FILE" > "$TMP"

# The key sits in the file, as Claude Code keeps its own: nothing has to be exported in every shell.
printf '\n[model_providers.gateway]\nname = "%s"\nbase_url = "%s/codex/v1"\nwire_api = "responses"\nexperimental_bearer_token = "%s"\nmodel_catalog_url = "%s/codex/v1/models"\n' \
  "$NAME" "$GATEWAY_URL" "$KEY" "$GATEWAY_URL" >> "$TMP"
mv "$TMP" "$FILE"
chmod 600 "$FILE" 2>/dev/null || true

printf '%s\n' "Codex now uses the gateway at $GATEWAY_URL."
[ -z "$BACKUP" ] || printf '%s\n' "The configuration as it was: $BACKUP"
printf '%s\n' "Start it with: codex"
