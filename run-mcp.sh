#!/bin/bash
# Wrapper to launch Meta Ads MCP with token from Keychain
#
# Shared Keychain helper (drak-ops): resolves through the installed package
# location, not a vendored copy — see drak_ops.keychain.keychain_shell_helper_path().
# The first python3 on PATH may lack drak_ops: a project venv (VS Code's Python
# activation) puts its own first, and the helper path came back empty. Try each
# candidate until one imports drak_ops; DRAK_OPS_PYTHONS replaces the list (tests).
DRAK_OPS_PYTHONS="${DRAK_OPS_PYTHONS:-python3 /usr/local/bin/python3 /opt/homebrew/bin/python3}"
HELPER=""
for PY in $DRAK_OPS_PYTHONS; do
  HELPER="$("$PY" -c 'from drak_ops.keychain import keychain_shell_helper_path as p; print(p())' 2>/dev/null || true)"
  [ -n "$HELPER" ] && [ -r "$HELPER" ] && break
  HELPER=""
done
if [ -z "$HELPER" ]; then
  echo "[FATAL] drak_ops helper import failed (tried: $DRAK_OPS_PYTHONS)." >&2
  echo "  A project venv may be active: run 'deactivate' before starting Claude, then /mcp reconnect." >&2
  exit 1
fi
source "$HELPER"

export META_ACCESS_TOKEN=$(keychain_get "META_ACCESS_TOKEN" "meta-ads-mcp" 2>/dev/null)
export META_ADS_DISABLE_LOGIN_LINK=1

if [ -z "$META_ACCESS_TOKEN" ]; then
  echo "[FATAL] META_ACCESS_TOKEN is empty -- Keychain lookup failed." >&2
  echo "  Fix: security add-generic-password -a meta-ads-mcp -s META_ACCESS_TOKEN -w 'YOUR_TOKEN' -U" >&2
  exit 1
fi

exec /Users/mark/claude-code/mcps/meta-ads-mcp/.venv/bin/python -m meta_ads_mcp
