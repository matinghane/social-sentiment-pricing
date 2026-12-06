"""The three dev-store checks, with Shopify mocked in a clean process.

This file does not import the Shopify client. Importing it here would run
before the stubbed shopify tests and change their settings.
"""

import importlib.util
import os
import subprocess
import sys

def _load_script():
    path = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "..", "scripts", "verify_dev_store.py")
    )
    spec = importlib.util.spec_from_file_location("verify_dev_store_checks", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_evaluate_sync_passes_when_counts_match_and_fails_on_duplicates():
    script = _load_script()
    links = [
        {"external_product_id": "101", "sync_enabled": True},
        {"external_product_id": "102", "sync_enabled": True},
    ]
    rows = script.evaluate_sync(["101", "102"], links, links)
    assert [row["result"] for row in rows] == ["PASS", "PASS", "PASS"]

    duplicated = links + [{"external_product_id": "101", "sync_enabled": True}]
    failed = script.evaluate_sync(["101", "102"], links, duplicated)
    assert failed[1]["result"] == "FAIL"
    assert "Second sync" in failed[1]["check"]


def test_missing_shopify_env_is_blocked(monkeypatch):
    script = _load_script()
    for name in ("SHOPIFY_SHOP_DOMAIN", "SHOPIFY_ACCESS_TOKEN", "INTEGRATION_ID"):
        monkeypatch.delenv(name, raising=False)
    rows = script._blocked(script._missing_shopify_env())
    assert {row["result"] for row in rows} == {"BLOCKED"}
    assert len(rows) == 3


def test_mocked_shopify_sync_matches_count_links_every_product_and_does_not_duplicate():
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    script = os.path.join(root, "scripts", "verify_dev_store.py")
    env = os.environ.copy()
    env["PYTHONPATH"] = os.path.join(root, "backend")
    completed = subprocess.run(
        [sys.executable, script, "--self-check"],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "DB product count matches Shopify" in completed.stdout
    assert "Second sync creates no duplicates" in completed.stdout
    assert "Every product is linked" in completed.stdout
    assert "OVERALL  PASS" in completed.stdout
