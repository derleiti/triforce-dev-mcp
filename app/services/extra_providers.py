"""Optional server-side OpenAI-compatible providers. No implicit billing consent."""

BASES = {
    "zai": "https://api.z.ai/api/paas/v4",
    "sambanova": "https://api.sambanova.ai/v1",
    "deepinfra": "https://api.deepinfra.com/v1/openai",
    "novita": "https://api.novita.ai/v3/openai",
}
KEYS = {p: p.upper() + "_API_KEY" for p in BASES}
CHAT_CONFIGS = {p: (url, KEYS[p].lower(), (KEYS[p],), 60.0) for p, url in BASES.items()}
ZAI_FREE = {"glm-4.7-flash", "glm-4.5-flash", "glm-4.6v-flash"}
