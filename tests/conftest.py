"""Never point an offline test at the service's OAuth database."""

import os

import pytest


@pytest.fixture(autouse=True)
def isolate_dev_oauth(monkeypatch, request, tmp_path):
    if not request.node.path.name.startswith(
        ("test_oauth_", "test_dev_mariadb", "test_dev_contributor_role")
    ):
        return
    socket = os.environ.get("TF_OAUTH_DISPOSABLE_TEST_SOCKET")
    if not socket:
        monkeypatch.setenv("TF_OAUTH_BACKEND", "sqlite")
        from app.services import dev_oauth

        monkeypatch.setattr(dev_oauth, "DIRECTORY", tmp_path / "offline-oauth")
        return
    from app.services import dev_oauth_maria as maria

    monkeypatch.setenv("TF_OAUTH_BACKEND", "mariadb")
    monkeypatch.setenv("TF_OAUTH_SOCKET", socket)
    monkeypatch.setenv("TF_OAUTH_DATABASE", "tf_test")
    monkeypatch.setenv("TF_OAUTH_USER", "tf_test")
    with maria.transaction() as db:
        db.execute("DELETE FROM grants")
