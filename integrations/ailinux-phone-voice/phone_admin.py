"""Local owner approval, deliberately unreachable from the voice model."""
import argparse
import hmac
import json
import os
from pathlib import Path
import secrets
import tempfile
import time

RUNTIME = Path('/run/triforce-phone-live')
TTL = 300


def atomic_json(path, value):
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix='.phone-')
    try:
        with os.fdopen(fd, 'w') as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(value, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def read_json(path):
    try:
        if path.is_symlink() or path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077:
            return None
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


class Approval:
    def __init__(self, path=RUNTIME):
        self.path = path
        self.request = path / 'request.json'
        self.grant = path / 'grant.json'

    def begin(self, call_id):
        self.clear()
        req = {'call': call_id, 'challenge': secrets.token_urlsafe(18),
               'expires': time.time() + TTL}
        atomic_json(self.request, req)
        return req

    def pending(self):
        req = read_json(self.request)
        if not req or not isinstance(req.get('expires'), (int, float)) or req['expires'] <= time.time():
            return None
        if not isinstance(req.get('call'), str) or not isinstance(req.get('challenge'), str):
            return None
        return req

    def approve(self, challenge):
        req = self.pending()
        if not req or not hmac.compare_digest(req['challenge'], challenge):
            return False
        atomic_json(self.grant, req)
        return True

    def is_candidate(self, call_id):
        req = read_json(self.request)
        return bool(call_id and req and req.get('call') == call_id)

    def authorized(self, call_id):
        req, grant = self.pending(), read_json(self.grant)
        return bool(req and grant and req['call'] == call_id and req == grant)

    def revoke(self):
        self.grant.unlink(missing_ok=True)

    def clear(self):
        self.revoke()
        self.request.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('status', 'approve', 'revoke'))
    parser.add_argument('challenge', nargs='?')
    args = parser.parse_args()
    control = Approval()
    if args.action == 'status':
        req = control.pending()
        if req:
            print('Pending owner-number call; expires in', int(req['expires'] - time.time()), 'seconds')
            print('Read-only grant:', 'active' if control.authorized(req['call']) else 'not approved')
            print('Local confirmation challenge:', req['challenge'])
        else:
            print('No pending owner-number call.')
    elif args.action == 'approve':
        if not args.challenge or not control.approve(args.challenge):
            raise SystemExit('No matching unexpired owner-number request.')
        print('Read-only diagnostics approved for this call only.')
    else:
        control.revoke()
        print('Read-only diagnostics revoked.')


if __name__ == '__main__':
    main()
