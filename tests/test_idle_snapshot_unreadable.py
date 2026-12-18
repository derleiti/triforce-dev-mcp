"""Idle snapshot must skip unreadable tracked files, not fail the cycle.

Regression: docker/wordpress/.../nova-ai-frontend.php is tracked, owned by
uid 82 with mode 640, so the service user cannot read it. create_snapshot
used to raise PermissionError on copy2 and every idle analysis cycle failed.
"""
import os
import subprocess

import pytest

from app.services.tristar import idle_worker


def test_snapshot_skips_unreadable_file(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root can read mode-000 files")
    root = tmp_path / "ws"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "readable.txt").write_text("ok\n")
    unreadable = root / "nova-ai-frontend.php"
    unreadable.write_text("<?php // uid-82 style\n")
    unreadable.chmod(0o000)
    if os.access(unreadable, os.R_OK):
        pytest.skip("filesystem ignores mode 000 for this user")
    try:
        snap = idle_worker.create_snapshot(root, snapshot_root=tmp_path / "snaps")
    finally:
        unreadable.chmod(0o644)
    assert (snap / "readable.txt").read_text() == "ok\n"
    assert not (snap / "nova-ai-frontend.php").exists()
