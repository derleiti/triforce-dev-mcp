"""A fixed read-only diagnostic capability, with no arbitrary tool dispatch."""
import asyncio
import shutil
import os
from urllib.request import build_opener, ProxyHandler, HTTPRedirectHandler

PUBLIC_CONTEXT = (
    'Du bist Nova, die KI-Sprachassistenz von AILinux. AILinux ist ein '
    'Linux- und KI-Projekt; TriForce verbindet KI-Modelle, Agenten und MCP. '
    'Hilf auf Deutsch bei Fragen zu AILinux, Linux, TriForce und AICoder. '
    'Unterscheide gesicherte Fakten von Vermutungen. Offizielle Anlaufstellen '
    'sind ailinux.me und api.ailinux.me. Du bist eine eigenstaendige '
    'Telefoninstanz und hast keinen Zugriff auf andere ChatGPT-Gespraeche. '
    'Keine Kontodaten, keine Geheimnisse, keine Systemaenderungen. '
    'Halte Antworten kurz, natuerlich und fuer ein Telefongespraech geeignet.'
)
UNITS = ('triforce.service', 'asterisk.service', 'triforce-phone-voice.service',
         'triforce-phone-live.service', 'redis-server.service')


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def health():
    try:
        with build_opener(ProxyHandler({}), NoRedirect()).open(
            'http://172.17.0.1:9000/health', timeout=2
        ) as response:
            return 'erreichbar (HTTP 200)' if response.status == 200 else 'nicht bereit'
    except (OSError, ValueError):
        return 'nicht erreichbar oder noch nicht bestaetigt'


async def unit_state(name):
    if name not in UNITS:
        raise ValueError('Unit is not allowlisted')
    proc = await asyncio.create_subprocess_exec('/usr/bin/systemctl', 'is-active', name,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        data, _ = await asyncio.wait_for(proc.communicate(), 2)
        state = data.decode(errors='replace').strip()
        return state if state in ('active','inactive','failed','activating','deactivating','reloading') else 'unbekannt'
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return 'unbekannt'


async def diagnostics(approval=None, call_id=None):
    public = 'TriForce-Health: ' + await asyncio.to_thread(health) + '.'
    # The model and caller cannot grant access. Check local authorization
    # before collecting private diagnostics and again before returning them.
    if approval is None or not approval.authorized(call_id):
        return public + ' Interne Diagnosen sind nicht freigegeben. Keine Systemaenderungen moeglich.'
    states = await asyncio.gather(*(unit_state(name) for name in UNITS))
    disk = shutil.disk_usage('/')
    load = os.getloadavg()[0]
    if not approval.authorized(call_id):
        return public + ' Interne Freigabe abgelaufen.'
    info = ', '.join(f'{name}: {state}' for name, state in zip(UNITS, states))
    return f'{public} Lokal freigegebene Nur-Lese-Diagnose: {info}. Systemplatte {disk.used/disk.total*100:.0f} Prozent belegt; Last (1 Minute) {load:.2f}. Keine Systemaenderungen moeglich.'
