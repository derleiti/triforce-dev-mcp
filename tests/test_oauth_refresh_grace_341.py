"""Entry 341: refresh grace, outcome logging, admin cache, resource hardening."""
import asyncio, json, logging, threading, time
import pytest
from fastapi import HTTPException
from app.services import dev_oauth as auth
URI="https://chatgpt.com/connector_platform_oauth_redirect"; VERIFIER="x"*64
IDENTITY={"provider":"google","email":auth.OWNER}
@pytest.fixture(autouse=True)
def oauth_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(auth,"DIRECTORY",tmp_path/"oauth"); auth._admin_cache.clear()
def seed(kind,data,ttl=600,family="fam"):
    with auth.transaction() as db: return auth.save(db,kind,data,ttl,family)
def seed_code():
    return seed("code",dict(client_id="tf-test",redirect_uri=URI,challenge=auth.pkce(VERIFIER),identity=IDENTITY,aud=auth.RESOURCE),ttl=60)
def first_tokens():
    return auth._exchange(dict(grant_type="authorization_code",code=seed_code(),client_id="tf-test",redirect_uri=URI,code_verifier=VERIFIER,resource=auth.RESOURCE))
def refresh(token,**over):
    form=dict(grant_type="refresh_token",refresh_token=token,client_id="tf-test",resource=auth.RESOURCE); form.update(over); return auth._exchange(form)
def kinds():
    with auth.transaction() as db: return [r[0] for r in db.execute("SELECT kind FROM grants")]
def age_spent(seconds):
    with auth.transaction() as db:
        row=db.execute("SELECT `key`,data FROM grants WHERE kind='spent'").fetchone()
        data=auth.decode(row[1]); data["spent_at"]=int(time.time())-seconds
        db.execute("UPDATE grants SET data=? WHERE `key`=?",(auth.encode(data),row[0]))

def test_reuse_in_grace_ok_and_logged(caplog):
    first=first_tokens(); second=refresh(first["refresh_token"]); assert second
    with caplog.at_level(logging.WARNING,logger="ailinux.oauth"):
        third=refresh(first["refresh_token"])
    assert third and third["access_token"]
    assert "reason=spent_reuse_grace" in caplog.text
    assert first["refresh_token"] not in caplog.text
    assert "refresh" in kinds()

def test_reuse_after_grace_revokes_family(caplog):
    first=first_tokens(); second=refresh(first["refresh_token"]); age_spent(auth.REFRESH_GRACE+1)
    with caplog.at_level(logging.WARNING,logger="ailinux.oauth"):
        assert refresh(first["refresh_token"]) is None
    assert "reason=spent_reuse_revoked" in caplog.text
    assert refresh(second["refresh_token"]) is None  # family dead

def test_foreign_client_revokes_family():
    first=first_tokens(); second=refresh(first["refresh_token"])
    assert refresh(first["refresh_token"],client_id="evil") is None
    assert refresh(second["refresh_token"]) is None

def test_foreign_resource_revokes_family():
    first=first_tokens()
    assert refresh(first["refresh_token"],resource="https://evil.example/mcp") is None
    assert "refresh" not in kinds()

def test_missing_resource_refresh_accepted_logged_rotates(caplog):
    first=first_tokens()
    form=dict(grant_type="refresh_token",refresh_token=first["refresh_token"],client_id="tf-test")
    with caplog.at_level(logging.INFO,logger="ailinux.oauth"):
        second=auth._exchange(form)
    assert second and second["access_token"]
    assert "oauth_resource_missing endpoint=token" in caplog.text
    assert "reason=rotated" in caplog.text
    assert refresh(second["refresh_token"])  # family lives, correct resource ok

def test_expired_refresh_clean_rejection():
    token=seed("refresh",dict(client_id="tf-test",identity=IDENTITY,aud=auth.RESOURCE),ttl=-1)
    assert refresh(token) is None

def test_parallel_refreshes_one_rotation_family_lives():
    first=first_tokens(); results=[]
    threads=[threading.Thread(target=lambda: results.append(refresh(first["refresh_token"]))) for _ in range(10)]
    [t.start() for t in threads]; [t.join() for t in threads]
    assert all(results) and len(results)==10
    assert kinds().count("spent")==1  # exactly one rotation of the original
    assert refresh(results[0]["refresh_token"])  # family lives

def test_admin_cache_positive_only_and_revocation_after_ttl(monkeypatch):
    calls={"n":0}; state={"ok":True}
    async def fake_wordpress(action,payload):
        calls["n"]+=1
        if not state["ok"]: raise HTTPException(403,"WordPress-Zugriff verweigert")
        return {"uid":7}
    monkeypatch.setattr(auth,"wordpress",fake_wordpress)
    identity={"provider":"wordpress","ticket":"t-1","uid":7,"email":auth.OWNER}
    asyncio.run(auth.check_admin(identity)); asyncio.run(auth.check_admin(identity))
    assert calls["n"]==1  # cached positive
    # expire cache, revocation now propagates
    for k in list(auth._admin_cache): auth._admin_cache[k]=time.time()-1
    state["ok"]=False
    with pytest.raises(HTTPException): asyncio.run(auth.check_admin(identity))
    # 403 never cached: next call hits wordpress again
    n=calls["n"]
    with pytest.raises(HTTPException): asyncio.run(auth.check_admin(identity))
    assert calls["n"]==n+1


def test_wp_check_failed_logged_grant_not_consumed(caplog, monkeypatch):
    first=first_tokens()
    state={"ok":False}
    async def fake_check_admin(identity):
        if not state["ok"]: raise HTTPException(403,"WordPress-Zugriff verweigert")
    monkeypatch.setattr(auth,"check_access",fake_check_admin)
    form=dict(grant_type="refresh_token",refresh_token=first["refresh_token"],client_id="tf-test",resource=auth.RESOURCE)
    with caplog.at_level(logging.WARNING,logger="ailinux.oauth"):
        with pytest.raises(HTTPException) as exc: asyncio.run(auth.exchange(form))
    assert exc.value.status_code==403
    assert "oauth_token grant=refresh_token result=error reason=wp_check_failed" in caplog.text
    assert "client_id_hash=" in caplog.text and "tf-test" not in caplog.text
    assert first["refresh_token"] not in caplog.text
    assert auth.digest(first["refresh_token"]) not in caplog.text
    # token not consumed: once WP proof is ok again, same grant exchanges
    state["ok"]=True
    assert asyncio.run(auth.exchange(form))
