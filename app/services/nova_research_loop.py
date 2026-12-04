"""
Nova Research Loop v1.0
========================
Code-Scan → Mail → Zombie-Reply → Implementation → Shadow-Test → Production
"""
from __future__ import annotations
import asyncio, hashlib, logging, re, time
from typing import Optional
logger = logging.getLogger("ailinux.research_loop")

RESEARCH_AGENT_PROMPT = """\
Du bist der TriForce Research-Agent. Analysiere den Codebase und entwickle Vorschläge.

AUFGABE:
1. Code scannen (code_tree, code_read, dev_analyze, dev_links)
2. Konkrete Verbesserungen, Bugs, Features identifizieren
3. Pro Finding: internen Bericht zurückgeben

REGELN: Kein Code ändern. Nur Proposals. Kein git, kein shell.

E-MAIL FORMAT:
Betreff: [RESEARCH] <kurze Beschreibung>
Inhalt: Was gefunden | Warum wichtig | Konkrete Änderung (Datei + Zeile) | Risiko (low/mid/high) | Aufwand (klein/mittel/groß)

Keine E-Mails versenden; Bericht ausschließlich als Antwort zurückgeben.
Dann: TASK_COMPLETE
"""

IMPLEMENTATION_PROMPT_TEMPLATE = """\
Du bist der TriForce Implementation-Agent. Dieses Research-Proposal wurde genehmigt:

PROPOSAL: {subject}
ANMERKUNGEN: {notes}

WORKFLOW:
1. Code lesen (code_read, code_tree)
2. Auf zombie-pc (10.10.0.2) implementieren via remote_task / agent_call
3. Testen:
   - Syntax-Check: python3 -m py_compile <file>
   - Import-Check: python3 -c "import <module>"
   - Funktionstest wenn möglich
4. GRÜN → Production: git add + commit "feat: [RESEARCH-IMPL] {short_subject}" + push + restart
   → notify_send "✅ Deployed: {short_subject}"
5. ROT → KEIN Deploy, kein Push
   → notify_send "❌ Failed: {short_subject} — <Fehler>"
   → Änderungen rückgängig

SICHERHEIT: git status vor erstem Commit. Bei Unsicherheit: notify und warten.
Dann: TASK_COMPLETE
"""

_APPROVED = re.compile(r"\b(umsetzen|implement|ok|okay|ja|yes|do it|go ahead|approved|mach das|bauen|go)\b", re.I)
_SKIP     = re.compile(r"\b(skip|nein|no|nicht|later|später|ignore|ignorieren|abbrechen|cancel|nope)\b", re.I)
_AUTHORIZED_SENDERS = {"admin@ailinux.me","zombie@ailinux.me","markus@ailinux.me","derleiti@gmail.com"}

_sent: dict = {}
COOLDOWN = 86400 * 3

def _hash(s): return hashlib.sha1(s.lower().encode()).hexdigest()[:10]
def _already_sent(s): return (time.time() - _sent.get(_hash(s), 0)) < COOLDOWN
def _mark_sent(s): _sent[_hash(s)] = time.time()

def parse_reply(body: str) -> Optional[str]:
    b = body.strip().lower()[:500]
    if _APPROVED.search(b): return "implement"
    if _SKIP.search(b): return "skip"
    return None

async def handle_research_reply(subject: str, reply_body: str, sender: str) -> None:
    # Email sender and content are not authenticated execution authority.
    logger.info("Research email approval ignored; use authenticated task channel")

async def handle_admin_mail(subject: str, body: str) -> None:
    # Public inbox has a single owner: notification_manager.
    logger.info("Legacy admin mail handler disabled")

async def run_daily_scan() -> None:
    logger.info("research_loop: Täglicher Scan startet")
    try:
        from .agent_spawner import get_agent_spawner
        await get_agent_spawner().spawn_for_issue(
            issue_type="research_agent",
            context=RESEARCH_AGENT_PROMPT + (
                "\n\nHeute: Analysiere app/routes/, app/services/, app/mcp/ auf:\n"
                "- Unbehandelte Exceptions\n- Performance-Hotspots\n"
                "- Missing Input-Validation\n- Agent-Integration Verbesserungen\n"
                "Pro Finding = separater Abschnitt."
            ),
            source="daily_scheduler",
        )
    except Exception as e:
        logger.error(f"research_loop.run_daily_scan: {e}")

_processed_uids: set = set()
_last_mail_check = 0.0
_last_scan = 0.0
MAIL_CHECK_INTERVAL = 300
SCAN_INTERVAL = 86400
REDIS_KEY_PROCESSED_UIDS = "nova:mail:processed_uids"

def _load_processed_uids_from_redis() -> set:
    """Load processed mail UIDs from Redis for persistence across restarts."""
    try:
        import redis
        r = redis.Redis(host="localhost", port=6379, db=0, decode_responses=True)
        members = r.smembers(REDIS_KEY_PROCESSED_UIDS)
        return set(members) if members else set()
    except Exception as e:
        logger.warning(f"Redis load _processed_uids failed: {e}")
        return set()

def _save_uid_to_redis(uid: str) -> None:
    """Persist a processed UID to Redis."""
    try:
        import redis
        r = redis.Redis(host="localhost", port=6379, db=0, decode_responses=True)
        r.sadd(REDIS_KEY_PROCESSED_UIDS, uid)
        r.expire(REDIS_KEY_PROCESSED_UIDS, 604800)  # 7 days TTL
    except Exception:
        pass

async def check_mail_replies() -> None:
    """Public mail is handled exclusively by the notification manager."""
    return

async def research_loop_tick() -> None:
    global _last_scan
    await check_mail_replies()
    if time.time() - _last_scan >= SCAN_INTERVAL:
        await run_daily_scan()
        _last_scan = time.time()
