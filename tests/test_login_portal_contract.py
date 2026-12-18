"""Login portal deep links + ProjectSheets CSP contract (static)."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOGIN = ROOT / "docker/wordpress/login.ailinux.me/index.html"
VHOST = ROOT / "docker/wordpress/apache/vhosts/vhost-projectsheets.ailinux.me.conf"


def test_register_tab_deep_link():
    html = LOGIN.read_text(encoding="utf-8")
    assert "params.get('tab')==='register'" in html
    assert """document.querySelector('[data-tab="register"]')""" in html
    # Register auto-login still completes the pending redirect/app login.
    assert "completeBrowserLogin" in html


def test_projectsheets_vhost_csp_allows_login_portal():
    conf = VHOST.read_text(encoding="utf-8")
    assert "form-action 'self' https://ailinux.me https://login.ailinux.me;" in conf
    assert "LocationMatch" in conf and "/oauth/" in conf and "/login" in conf
