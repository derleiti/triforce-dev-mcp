"""Secret-file denylist shared by server-side file-read tools (C2).

A path is secret when any component is a well-known credential directory
or the file name matches a credential pattern.  The check is name-based
only; callers must pass the *resolved* path so a symlink inside an
allowed root cannot smuggle a secret file past the denylist.

Deliberately not blocked: ``.env.example``/``.env.sample``/``.env.template``
(placeholders), ``*.pub`` public keys, and source files whose name merely
mentions tokens/secrets (e.g. ``token_counter.py``) -- blocking those
would break legitimate code reading without protecting a credential.
"""
from __future__ import annotations

import re
from pathlib import Path

SECRET_DIR_NAMES = frozenset({
    ".ssh", ".gnupg", ".aws", ".kube", ".docker", "secrets", "credentials",
})

_SECRET_EXACT_NAMES = frozenset({
    ".netrc", ".pgpass", ".npmrc", ".pypirc", ".htpasswd", "htpasswd",
    "shadow", "wp-config.php", "auth.json", "secrets.py",
})

_SECRET_SUFFIXES = frozenset({
    ".pem", ".key", ".p12", ".pfx", ".keystore", ".jks", ".ppk", ".kdbx",
})

_ENV_PLACEHOLDERS = frozenset({".env.example", ".env.sample", ".env.template"})

_PRIVATE_KEY_RE = re.compile(r"^id_(rsa|ed25519|ecdsa|dsa)(\..*)?$")
_CREDENTIALS_RE = re.compile(r"^credentials?([._-].*)?$")
_SERVICE_ACCOUNT_RE = re.compile(r"^service[-_]account.*\.json$")

# Name words that mark a data/config file as credential-bearing.  Code and
# documentation suffixes are exempt (see module docstring).
_SECRET_WORDS = frozenset({
    "secret", "secrets", "token", "tokens", "password", "passwords", "passwd",
    "credential", "credentials", "apikey",
})
_CODE_SUFFIXES = frozenset({
    ".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".c",
    ".cpp", ".h", ".hpp", ".sh", ".md", ".rst", ".html", ".css",
})


def is_secret_path(path, *, word_patterns: bool = True) -> bool:
    """Return True when *path* names a credential file or directory.

    ``word_patterns=False`` skips the secret/token/password name-word check
    for directory targets (list/find/size): a directory that merely
    mentions "secret" in its name is not a credential, and files inside it
    are still checked individually on read.
    """
    try:
        parts = [part.lower() for part in Path(str(path)).parts if part not in ("/", "")]
    except Exception:
        return True  # fail closed on unparseable input
    if not parts:
        return True
    if any(part in SECRET_DIR_NAMES for part in parts):
        return True
    name = parts[-1]
    if name in _ENV_PLACEHOLDERS or name.endswith(".pub"):
        return False
    if name == ".env" or name.startswith(".env."):
        return True
    if name in _SECRET_EXACT_NAMES:
        return True
    if Path(name).suffix in _SECRET_SUFFIXES:
        return True
    if _PRIVATE_KEY_RE.match(name) or _CREDENTIALS_RE.match(name):
        return True
    if _SERVICE_ACCOUNT_RE.match(name):
        return True
    if word_patterns and Path(name).suffix not in _CODE_SUFFIXES:
        words = set(re.split(r"[-_.]+", Path(name).stem))
        if words & _SECRET_WORDS:
            return True
        if "api" in words and "key" in words:
            return True
        if "private" in words and "key" in words:
            return True
    return False
