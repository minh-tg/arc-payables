"""The ERPNext demo scripts stay on this machine and never echo a credential."""

from __future__ import annotations

import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "script" / "erpnext-demo.sh"
RESET = ROOT / "script" / "erpnext-demo-reset.sh"
LIVE = ROOT / "script" / "erpnext-live-demo.sh"
SECRET = "very-secret-value-do-not-print"


@pytest.mark.parametrize("script", [DEMO, RESET, LIVE])
def test_the_script_parses(script):
    assert subprocess.run(["bash", "-n", str(script)], capture_output=True).returncode == 0


@pytest.mark.parametrize("script", [DEMO, RESET])
def test_a_remote_erpnext_url_is_refused_before_any_request(script, tmp_path):
    env_file = tmp_path / "remote.env"
    env_file.write_text(f"FRAPPE_URL=https://erp.example.com\nFRAPPE_API_KEY=k\nFRAPPE_API_SECRET={SECRET}\n")
    result = subprocess.run(
        ["bash", str(script)],
        capture_output=True,
        text=True,
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), "ERP_ENV_FILE": str(env_file)},
    )
    assert result.returncode == 2
    assert "must be http://127.0.0.1 or http://localhost" in result.stderr
    assert SECRET not in result.stdout + result.stderr


def test_a_missing_credentials_file_is_a_clear_error(tmp_path):
    result = subprocess.run(
        ["bash", str(DEMO)],
        capture_output=True,
        text=True,
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), "ERP_ENV_FILE": str(tmp_path / "absent.env")},
    )
    assert result.returncode == 2 and "No sandbox credentials" in result.stderr


def test_the_demo_simulates_payments_clears_the_environment_and_binds_to_loopback():
    text = DEMO.read_text()
    assert "PAYMENT_PROVIDER=mock" in text
    assert "env -i" in text
    assert "--host 127.0.0.1" in text and "0.0.0.0" not in text
    assert "CIRCLE_" not in text and "PRIVATE_KEY" not in text and "sops" not in text.lower()


def test_neither_script_prints_the_key_or_secret():
    for script in (DEMO, RESET):
        text = script.read_text()
        for name in ("key", "secret"):
            assert f'echo "${name}' not in text and f"printf '%s\\n' \"${name}" not in text
    assert "FRAPPE_API_SECRET" not in "\n".join(
        line for line in DEMO.read_text().splitlines() if line.lstrip().startswith(("echo", "printf"))
    )


def test_the_credentials_file_lives_in_a_git_ignored_directory():
    ignored = subprocess.run(["git", "check-ignore", "-q", ".secret/erpnext-sandbox.env"], cwd=ROOT).returncode
    assert ignored == 0


def test_the_live_launcher_refuses_a_remote_erpnext_before_any_request(tmp_path):
    erp = tmp_path / "erp.env"
    erp.write_text(f"FRAPPE_URL=https://erp.example.com\nFRAPPE_API_KEY=k\nFRAPPE_API_SECRET={SECRET}\n")
    live = tmp_path / "live.env"
    live.write_text(f"CIRCLE_API_KEY={SECRET}\nPERMIT_SIGNING_PRIVATE_KEY={SECRET}\n")
    result = subprocess.run(
        ["bash", str(LIVE)],
        capture_output=True,
        text=True,
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), "ERP_ENV_FILE": str(erp), "LIVE_ENV_FILE": str(live)},
    )
    assert result.returncode == 2
    assert "must be http://127.0.0.1 or http://localhost" in result.stderr
    assert SECRET not in result.stdout + result.stderr


def test_the_live_launcher_reads_only_named_variables_and_clears_the_environment():
    text = LIVE.read_text()
    assert "env -i" in text and "--host 127.0.0.1" in text and "0.0.0.0" not in text
    assert "'FRAPPE_[A-Z0-9_]+'" in text
    assert "CIRCLE_[A-Z0-9_]+|PERMIT_SIGNING_(PRIVATE_KEY|ADDRESS)" in text
    assert "PAYMENT_PROVIDER=circle" in text and "WORKER_AUTOPAY=false" in text
    assert "sops" not in text.lower()


def test_the_live_launcher_says_plainly_that_confirming_spends_test_usdc():
    assert "confirming a payment sends test USDC" in LIVE.read_text()


def test_the_reset_script_takes_only_a_small_decimal_amount():
    for bad in ("abc", "1.234", "-5", ""):
        result = subprocess.run(
            ["bash", str(RESET), "--amount", bad],
            capture_output=True,
            text=True,
            env={"PATH": os.environ["PATH"], "HOME": "/nonexistent"},
        )
        assert result.returncode == 2 and "--amount takes a USD figure" in result.stderr


def test_the_reset_script_moves_the_supplier_out_of_the_parent_group(tmp_path):
    """ERPNext 15.129.2 refuses every change to a supplier that stays in "All Supplier Groups"."""
    changes = []

    class ERPNext(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()

        def do_PUT(self):
            changes.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(417)  # The script stops here, so nothing after this request runs.
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), ERPNext)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    env_file = tmp_path / "local.env"
    env_file.write_text(
        f"FRAPPE_URL=http://127.0.0.1:{server.server_port}\nFRAPPE_API_KEY=k\nFRAPPE_API_SECRET={SECRET}\n"
    )
    try:
        result = subprocess.run(
            ["bash", str(RESET)],
            capture_output=True,
            text=True,
            timeout=30,
            env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), "ERP_ENV_FILE": str(env_file)},
        )
    finally:
        server.shutdown()
        server.server_close()
    assert result.returncode != 0
    assert changes == [{"custom_usdc_wallet_verified": 0, "supplier_group": "Services"}]
