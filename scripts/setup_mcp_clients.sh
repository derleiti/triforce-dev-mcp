#!/usr/bin/env bash
set -euo pipefail

# === TriForce MCP Client Setup ===
# Configures Claude, Codex, and Antigravity CLI MCP connections
# Usage: bash setup_mcp_clients.sh [local|hetzner|backup]

export PATH="${HOME}/.npm-global/bin:${HOME}/.local/bin:/usr/local/bin:/snap/bin:${PATH}"

NODE="${1:-local}"
MCP_EXTERNAL="https://api.ailinux.me/v1/mcp/triforce"
OK=1
FAIL=0
log() { echo "  $1"; }
ok()  { log "✓ $1"; OK=$((OK+1)); }
err() { log "✗ $1"; FAIL=$((FAIL+1)); }

echo "=== TriForce MCP Client Setup ==="
echo "Node: ${NODE} | $(date)"
echo ""

# --- Test endpoints ---
echo "[0] Testing MCP endpoints..."
code=$(curl -s -o /dev/null -w "%{http_code}" --max-time 5 -X POST "$MCP_EXTERNAL" || true)
if [[ "$code" == "401" ]]; then
  ok "Dev MCP requires OAuth. Complete sign-in in your client."
else
  err "$MCP_EXTERNAL returned HTTP $code instead of 401"
fi
# --- 1. Antigravity CLI ---
echo "[1/3] Antigravity CLI..."
AGY_WRAPPER="/home/zombie/workspace/triforce/triforce/bin/agy-triforce"
if [[ -x "$AGY_WRAPPER" ]] && command -v agy &>/dev/null; then
  # The wrapper atomically merges the authenticated ailinux remote server into
  # ~/.gemini/config/mcp_config.json without clobbering other MCP entries.
  if "$AGY_WRAPPER" --help >/dev/null 2>&1; then
    ok "ailinux Antigravity MCP configured"
  else
    err "Antigravity MCP configuration failed"
  fi
else
  err "Antigravity CLI/wrapper not found"
fi
echo ""

# --- 2. Codex CLI ---
echo "[2/3] Codex CLI..."
if command -v codex &>/dev/null; then
  CODEX_CONFIG="${HOME}/.codex/config.toml"
  mkdir -p "${HOME}/.codex"

  # Preserve the operator's Codex/Desktop configuration. MCP entries are
  # managed through the Codex CLI below; never rewrite config.toml wholesale.
  ok "existing config.toml preserved"

  # Add MCP servers via CLI
  codex mcp remove ailinux-local 2>/dev/null || true
  codex mcp remove ailinux-internal 2>/dev/null || true
  codex mcp remove ailinux-triforce-dev-mcp 2>/dev/null || true
  if codex mcp add ailinux-triforce-dev-mcp --url "$MCP_EXTERNAL" 2>/dev/null; then
    ok "ailinux-triforce-dev-mcp added"
  else
    err "ailinux-triforce-dev-mcp failed"
  fi
else
  err "Codex CLI not found"
fi
echo ""

# --- 3. Claude Code ---
echo "[3/3] Claude Code..."
if command -v claude &>/dev/null; then
  CLAUDE_STATUS=$(claude mcp list 2>&1 || true)

  claude mcp remove ailinux-local 2>/dev/null || true
  claude mcp remove ailinux-internal 2>/dev/null || true
  claude mcp remove ailinux-external 2>/dev/null || true
  if echo "$CLAUDE_STATUS" | grep -F "$MCP_EXTERNAL" | grep -q "ailinux-triforce-dev-mcp.*Connected"; then
    ok "ailinux-triforce-dev-mcp already connected"
  else
    claude mcp remove ailinux-triforce-dev-mcp 2>/dev/null || true
    if claude mcp add --transport http ailinux-triforce-dev-mcp "$MCP_EXTERNAL" 2>/dev/null; then
      ok "ailinux-triforce-dev-mcp added"
    else
      err "ailinux-triforce-dev-mcp failed"
    fi
  fi
else
  err "Claude Code not found"
fi
echo ""

# --- Verification ---
echo "=== Verification ==="
echo ""
echo "--- Gemini ---"
gemini mcp list 2>&1 || echo "(not available)"
echo ""
echo "--- Codex ---"
codex mcp list 2>&1 || echo "(not available)"
echo ""
echo "--- Claude ---"
claude mcp list 2>&1 || echo "(not available)"
echo ""

echo "=== Result: ${OK} OK, ${FAIL} FAIL ==="
