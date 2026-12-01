"""BUG-074: a committed private key or secret token fails the CI scan.

Fixtures build markers by concatenation so this file is not itself a finding.
"""

import importlib.util
import subprocess
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location(
    "scan_secrets", _ROOT / "scripts" / "scan_secrets.py"
)
assert _SPEC is not None and _SPEC.loader is not None
scan_secrets = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(scan_secrets)


def _git_init(path: Path) -> None:
    subprocess.run(
        ["git", "init"],
        cwd=path,
        check=True,
        capture_output=True,
    )


def _track(path: Path, name: str, text: str) -> None:
    (path / name).write_text(text, encoding="utf-8")
    subprocess.run(["git", "add", name], cwd=path, check=True, capture_output=True)


def test_admin_token_fixture_fails(tmp_path: Path, capsys) -> None:
    secret = "shp" + "at_" + "fixture"
    _git_init(tmp_path)
    _track(tmp_path, "leak.txt", "token " + secret + "\n")

    code = scan_secrets.main(["scan_secrets.py", str(tmp_path)])
    out = capsys.readouterr().out

    assert code == 1
    assert out == "leak.txt: shopify_admin_token\n"
    assert secret not in out


def test_public_alchemy_host_passes(tmp_path: Path, capsys) -> None:
    _git_init(tmp_path)
    _track(
        tmp_path,
        "host.txt",
        "https://*.alchemy.com\nhttps://ethereum-sepolia-rpc.publicnode.com\n",
    )

    code = scan_secrets.main(["scan_secrets.py", str(tmp_path)])
    out = capsys.readouterr().out

    assert code == 0
    assert out == ""


def test_sqlalchemy_word_passes(tmp_path: Path, capsys) -> None:
    _git_init(tmp_path)
    _track(tmp_path, "orm.py", "from sqlalchemy import select\n")

    code = scan_secrets.main(["scan_secrets.py", str(tmp_path)])
    out = capsys.readouterr().out

    assert code == 0
    assert out == ""


def test_other_private_material_is_named_not_printed() -> None:
    samples = {
        "shopify_shared_secret": "shp" + "ss_" + "abc",
        "stripe_secret_key": "sk_" + "live_" + "abc",
        "stripe_restricted_key": "rk_" + "live_" + "abc",
        "aws_access_key_id": ("AK" + "IA") + ("A" * 16),
        "pem_private_key": "-----BEGIN " + "PRIVATE KEY-----",
        "pem_rsa_private_key": "-----BEGIN " + "RSA PRIVATE KEY-----",
        "alchemy_api_key": "https://eth-sepolia.alchemy.com/" + "v2/" + ("b" * 20),
    }
    safe = [
        "import sqlalchemy",
        "https://*.alchemy.com",
        "https://ethereum-sepolia-rpc.publicnode.com",
        "client_id = " + '"public-app-id"',
        "https://eth-sepolia.alchemy.com/" + "v2/",
    ]

    for rule, text in samples.items():
        assert scan_secrets.find_rules(text) == [rule]

    for text in safe:
        assert scan_secrets.find_rules(text) == []
