"""`scripts/verify_release_readiness.py` 동작 검증."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "verify_release_readiness.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("verify_release_readiness", SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_release_readiness_passes_in_dev_mode():
    mod = _load_module()
    report = mod.run_checks(strict_prod=False, repo_root=REPO_ROOT)
    assert report["ready"] is True, report
    assert report["counts"]["FAIL"] == 0
    names = {c["name"]: c["status"] for c in report["checks"]}
    assert names["alembic:heads"] == "PASS"
    assert names["frontend/public/calendar.js"] == "PASS"
    assert names["webapp/dist/index.html"] == "PASS"


def test_release_readiness_strict_prod_flags_missing_prod_config(monkeypatch):
    from teamflow.config import get_settings

    monkeypatch.setenv("DEBUG", "true")
    monkeypatch.setenv("ASR_BACKEND", "fake")
    monkeypatch.setenv("SMTP_HOST", "")
    get_settings.cache_clear()
    try:
        mod = _load_module()
        report = mod.run_checks(strict_prod=True, repo_root=REPO_ROOT)
        assert report["ready"] is False
        failed = {c["name"] for c in report["checks"] if c["status"] == "FAIL"}
        assert "debug_disabled" in failed
        assert "asr_backend_real" in failed
        assert "smtp_mail" in failed
    finally:
        get_settings.cache_clear()


def test_release_readiness_cli_json():
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--json"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ready"] is True
    assert payload["counts"]["PASS"] > 0
