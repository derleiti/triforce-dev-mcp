#!/bin/bash
# Rotiere den Gemini/Google API Key auf genau EINEN Env-Namen: GEMINI_API_KEY.
#
# Ablauf (Markus persoenlich, Key wird nie angezeigt und nie in einen Chat
# kopiert):
#   1) https://aistudio.google.com/apikey oeffnen, einloggen.
#   2) Neuen Key in einem Projekt OHNE verknuepftes Billing-Konto erzeugen
#      (Free Tier). Projektname notieren, Billing-Status pruefen.
#   3) Dieses Script auf dem Server ailinux ausfuehren und den Key verdeckt
#      einfuegen. Das Script testet den Key live (Header, nicht URL),
#      schreibt nur GEMINI_API_KEY in die Env-Datei, entfernt die Aliase
#      GOOGLE_AI_STUDIO_KEY / GOOGLE_GEMINI_KEY, setzt die Free-Tier-
#      Attestierung nur nach ausdruecklicher Bestaetigung, startet TriForce
#      neu und prueft, dass die Alias-Warnung weg ist.
#   4) Danach alte Keys in AI Studio / Google Cloud Console loeschen und den
#      neuen Key in KeePass speichern.
#
# Env-Overrides (nur fuer Tests): ROTATE_GEMINI_ENV_FILE,
# ROTATE_GEMINI_FREE_MODEL_IDS.
set -euo pipefail

ENV_FILE="${ROTATE_GEMINI_ENV_FILE:-/home/zombie/workspace/triforce/config/triforce.env}"
# Dokumentierte Free-Tier-Textmodelle, siehe GEMINI_DOCUMENTED_FREE_TEXT_IDS
# in app/routes/client_chat.py. Nur diese IDs werden attestiert.
FREE_MODEL_IDS="${ROTATE_GEMINI_FREE_MODEL_IDS:-gemini/gemini-3.8-flash,gemini/gemini-3.6-flash,gemini/gemini-3.5-flash-lite,gemini/gemini-3.1-flash-lite,gemini/gemini-2.5-flash-lite}"

if [ ! -f "$ENV_FILE" ] || [ ! -w "$ENV_FILE" ]; then
  echo "Env-Datei nicht schreibbar: $ENV_FILE" >&2
  exit 1
fi

echo "=== Gemini API Key Rotation (Single Name: GEMINI_API_KEY) ==="
echo "1) https://aistudio.google.com/apikey oeffnen und einloggen"
echo "2) Neuen Key in einem Projekt OHNE Billing erzeugen (Free Tier)"
echo "3) Key hier einfuegen - wird NICHT angezeigt:"
read -r -s -p "API Key: " NEW
echo
if [ "${#NEW}" -lt 20 ]; then
  echo "Key zu kurz / leer. Abbruch, nichts geaendert." >&2
  unset NEW
  exit 1
fi

TMP_RESP="$(mktemp)"
trap 'rm -f "$TMP_RESP"; unset NEW' EXIT

echo "Live-Test gegen Gemini API (Key nur im Header) ..."
# Key per curl-Config ueber stdin, damit er nicht in der Prozessliste steht.
HTTP="$(printf 'header = "x-goog-api-key: %s"\n' "$NEW" | curl -sS -K - \
  -o "$TMP_RESP" -w '%{http_code}' --max-time 15 \
  "https://generativelanguage.googleapis.com/v1beta/models" || echo "000")"
if [ "$HTTP" != "200" ]; then
  echo "Live-Test fehlgeschlagen: HTTP $HTTP. Abbruch, nichts geaendert." >&2
  exit 2
fi
CNT="$(python3 -c "import json,sys; print(len(json.load(open(sys.argv[1])).get('models', [])))" "$TMP_RESP")"
echo "OK: HTTP 200, $CNT Modelle entdeckt."

echo
echo "Free-Tier-Beleg: Das Projekt dieses Keys hat KEIN verknuepftes"
echo "Billing-Konto und keine kostenpflichtige Ueberziehung?"
read -r -p "Attestierung setzen (TRIFORCE_GEMINI_FREE_CONFIRMED)? [j/N] " CONFIRM
ATTEST=0
case "$CONFIRM" in
  j|J|ja|Ja|JA) ATTEST=1 ;;
  *) echo "Ohne Attestierung bleiben kuratierte Gemini-Modelle gesperrt (PR #225)." ;;
esac

BAK="${ENV_FILE}.bak.before-gemini-rotate-$(date +%Y%m%d-%H%M%S)"
cp -p "$ENV_FILE" "$BAK"
chmod 600 "$BAK"
echo "Backup (600): $BAK"

# Key ueber stdin an Python, nie ueber argv/Env. Entfernt die Aliase,
# setzt genau ein GEMINI_API_KEY, optional die Attestierung. Helper als
# Datei, weil ein Heredoc sonst die Pipe (den Key) als stdin ersetzt.
PY_HELPER="$(mktemp)"
cat > "$PY_HELPER" <<'PYEOF'
import os, sys, tempfile
env_file = sys.argv[1]
key = sys.stdin.read().strip()
if len(key) < 20:
    sys.exit("Key leer/zu kurz - Env-Datei unveraendert")
attest = os.environ.get("ATTEST") == "1"
free_ids = os.environ.get("FREE_MODEL_IDS", "")
drop = {"GEMINI_API_KEY", "GOOGLE_AI_STUDIO_KEY", "GOOGLE_GEMINI_KEY"}
if attest:
    drop |= {"TRIFORCE_GEMINI_FREE_CONFIRMED", "TRIFORCE_GEMINI_FREE_MODEL_IDS"}
lines = []
with open(env_file, encoding="utf-8") as fh:
    for line in fh:
        name = line.split("=", 1)[0].strip() if "=" in line else ""
        if name in drop:
            continue
        lines.append(line if line.endswith("\n") else line + "\n")
lines.append(f"GEMINI_API_KEY={key}\n")
if attest:
    lines.append("TRIFORCE_GEMINI_FREE_CONFIRMED=true\n")
    lines.append(f"TRIFORCE_GEMINI_FREE_MODEL_IDS={free_ids}\n")
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(env_file), prefix=".triforce.env.")
try:
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.writelines(lines)
    os.chmod(tmp, 0o600)
    os.replace(tmp, env_file)
except BaseException:
    try:
        os.unlink(tmp)
    except OSError:
        pass
    raise
PYEOF
printf '%s' "$NEW" | ATTEST="$ATTEST" FREE_MODEL_IDS="$FREE_MODEL_IDS" \
  python3 "$PY_HELPER" "$ENV_FILE"
rm -f "$PY_HELPER"
unset NEW
trap 'rm -f "$TMP_RESP"' EXIT

echo "Env-Namen nach Rotation (nur Namen, keine Werte):"
grep -E '^(GEMINI_API_KEY|GOOGLE_AI_STUDIO_KEY|GOOGLE_GEMINI_KEY|TRIFORCE_GEMINI_FREE_CONFIRMED|TRIFORCE_GEMINI_FREE_MODEL_IDS)=' \
  "$ENV_FILE" | cut -d= -f1

echo "TriForce neu starten ..."
sudo systemctl restart triforce
sleep 8
systemctl is-active triforce | sed 's/^/TriForce status: /'
echo "Health: $(curl -sS -o /dev/null -w '%{http_code}' --max-time 10 https://api.ailinux.me/health || echo FAIL)"
echo "Alias-Warnungen seit Neustart (erwartet: 0):"
sudo journalctl -u triforce --since '30 sec ago' --no-pager 2>/dev/null \
  | grep -c 'Multiple Gemini API key environment aliases' || true

echo
echo "Fertig. Jetzt noch:"
echo "  1) Neuen Key in KeePass speichern"
echo "  2) Alte Keys loeschen: https://aistudio.google.com/apikey"
echo "     bzw. https://console.cloud.google.com/apis/credentials"
echo "  3) Brumo Bescheid geben: Projektname + 'kein Billing' (KEIN Key!)"

