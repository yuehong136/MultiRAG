#!/bin/sh
# Points Claude Code at the model gateway at __GATEWAY_URL__.
# It puts a few entries into the "env" of Claude Code's settings.json and keeps a copy of the file as it was.
#
#   curl -fsSL __GATEWAY_URL__/claude-code/install.sh | GATEWAY_API_KEY=sk-... sh
set -eu

GATEWAY_URL='__GATEWAY_URL__'
MODEL='__MODEL__'
FAST_MODEL='__FAST_MODEL__'
KEY="${GATEWAY_API_KEY:-}"

fail() {
  printf '%s\n' "$*" >&2
  exit 1
}

[ -n "$KEY" ] || fail "Set GATEWAY_API_KEY to your gateway key, for example:
  curl -fsSL $GATEWAY_URL/claude-code/install.sh | GATEWAY_API_KEY=sk-... sh"
case "$KEY" in
  *[!A-Za-z0-9._-]*) fail "GATEWAY_API_KEY holds characters a gateway key never has." ;;
esac

# The key is checked before anything is written.
if command -v curl >/dev/null 2>&1; then
  status=$(curl -s -o /dev/null -w '%{http_code}' --max-time 20 -H "Authorization: Bearer $KEY" "$GATEWAY_URL/v1/usage" 2>/dev/null) || status=000
  case "$status" in
    200) ;;
    401) fail "The gateway at $GATEWAY_URL does not accept this key." ;;
    *) printf '%s\n' "Could not check the key with $GATEWAY_URL (status $status); the settings are written anyway." >&2 ;;
  esac
fi

DIR="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
FILE="$DIR/settings.json"
mkdir -p "$DIR"

ENTRIES="\"ANTHROPIC_BASE_URL\": \"$GATEWAY_URL/claude-code\", \"ANTHROPIC_AUTH_TOKEN\": \"$KEY\""
if [ -n "$MODEL" ]; then
  # Every model alias of Claude Code is named, so no call leaves under a Claude name.
  ENTRIES="$ENTRIES, \"ANTHROPIC_MODEL\": \"$MODEL\", \"ANTHROPIC_DEFAULT_OPUS_MODEL\": \"$MODEL\", \"ANTHROPIC_DEFAULT_SONNET_MODEL\": \"$MODEL\""
  ENTRIES="$ENTRIES, \"ANTHROPIC_DEFAULT_HAIKU_MODEL\": \"${FAST_MODEL:-$MODEL}\""
fi
ENTRIES="{$ENTRIES, \"CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY\": \"1\"}"
# What an earlier setup may have left there: replaced by the entries above, or taken out so it does not override them.
OWNED='["ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_SMALL_FAST_MODEL", "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY"]'

BACKUP=""
if [ -f "$FILE" ]; then
  BACKUP="$FILE.before-gateway-$(date +%Y%m%d%H%M%S)"
  cp "$FILE" "$BACKUP"
fi

export GW_FILE="$FILE" GW_ENTRIES="$ENTRIES" GW_OWNED="$OWNED"
if command -v python3 >/dev/null 2>&1; then
  python3 -c '
import json, os, sys

path = os.environ["GW_FILE"]
settings = {}
if os.path.exists(path):
    try:
        with open(path, encoding="utf-8-sig") as handle:
            text = handle.read()
        settings = json.loads(text) if text.strip() else {}
    except ValueError:
        sys.exit("settings.json is not valid JSON. Nothing was changed.")
if not isinstance(settings, dict):
    sys.exit("settings.json does not hold a JSON object. Nothing was changed.")
env = settings.get("env") if isinstance(settings.get("env"), dict) else {}
for name in json.loads(os.environ["GW_OWNED"]):
    env.pop(name, None)
env.update(json.loads(os.environ["GW_ENTRIES"]))
settings["env"] = env
with open(path, "w", encoding="utf-8") as handle:
    json.dump(settings, handle, indent=2, ensure_ascii=False)
    handle.write("\n")
' || exit 1
elif command -v node >/dev/null 2>&1; then
  node -e '
const fs = require("fs");
const path = process.env.GW_FILE;
const stop = (message) => { console.error(message); process.exit(1); };
let settings = {};
if (fs.existsSync(path)) {
  const text = fs.readFileSync(path, "utf8").replace(/^\uFEFF/, "");
  try { settings = text.trim() ? JSON.parse(text) : {}; } catch (error) { stop("settings.json is not valid JSON. Nothing was changed."); }
}
if (settings === null || typeof settings !== "object" || Array.isArray(settings)) stop("settings.json does not hold a JSON object. Nothing was changed.");
const env = settings.env && typeof settings.env === "object" && !Array.isArray(settings.env) ? settings.env : {};
for (const name of JSON.parse(process.env.GW_OWNED)) delete env[name];
Object.assign(env, JSON.parse(process.env.GW_ENTRIES));
settings.env = env;
fs.writeFileSync(path, JSON.stringify(settings, null, 2) + "\n");
' || exit 1
elif [ ! -f "$FILE" ]; then
  printf '{\n  "env": %s\n}\n' "$ENTRIES" > "$FILE"
else
  fail "Neither python3 nor node was found to merge into the existing $FILE.
Add these entries to its \"env\" yourself:
$ENTRIES"
fi
chmod 600 "$FILE" 2>/dev/null || true

printf '%s\n' "Claude Code now uses the gateway at $GATEWAY_URL."
[ -z "$BACKUP" ] || printf '%s\n' "The settings as they were: $BACKUP"
printf '%s\n' "Start it with: claude"
