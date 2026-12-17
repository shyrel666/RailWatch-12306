"""Verify the built runtime restores SQLite orders and protects notification secrets.

Windows protects secrets with DPAPI. macOS keeps them in the default keychain,
which CI points at a temporary keychain before running this script. Only the
loopback HTTPS fixture receives a test message. No browser, 12306 login or
external service is involved.

Usage: python tests/runtime_order_smoke.py [--exe PATH_TO_RUNTIME] [--non-ascii-profile]

--non-ascii-profile keeps the data under a folder named like a Chinese account
with a space in it; on Windows the runtime is also copied there and run from the
copy, the way a per-user install sits under C:\\Users\\<account>.
"""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ssl
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from railwatch_orders import OrderIntent, OrderJournal, OrderResult
from railwatch_preferences import KEYCHAIN_SERVICE, keychain_account
from scripts.ci_keychain import use_test_keychain
from scripts.smoke_profile import install_under_profile, temporary_profile

IS_MACOS = sys.platform == "darwin"
CONFIG = {"from_station_cn": "北京", "to_station_cn": "上海", "date": "2026-09-10",
          "train_code": "G101", "seat_keyword": "二等座", "passengers": "测试乘客"}


def default_executable() -> Path:
    executable = "railwatch_runtime.exe" if sys.platform == "win32" else "railwatch_runtime"
    return ROOT / "dist-runtime" / "railwatch_runtime" / executable


def isolated_environment(home: str) -> dict:
    """Point the runtime's data directory at a temporary folder."""
    if sys.platform == "win32":
        return dict(os.environ, LOCALAPPDATA=home, APPDATA=home)
    if IS_MACOS and not os.environ.get("RAILWATCH_TEST_KEYCHAIN"):
        raise RuntimeError("macOS smoke requires a temporary RAILWATCH_TEST_KEYCHAIN")
    use_test_keychain(home)
    return dict(os.environ, HOME=home)


def data_directory(home: str) -> Path:
    if sys.platform == "win32":
        return Path(home) / "railwatch-12306"
    if IS_MACOS:
        return Path(home) / "Library" / "Application Support" / "railwatch-12306"
    return Path(home) / ".local" / "share" / "railwatch-12306"


def keychain_item_exists(account=None) -> bool:
    command = ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE]
    if account is not None:
        command.extend(["-a", account])
    command.append(os.environ["RAILWATCH_TEST_KEYCHAIN"])
    found = subprocess.run(command, capture_output=True, text=True)
    return found.returncode == 0


class RuntimeSession:
    """Drive the runtime over JSON lines and retain the events for redaction checks."""

    def __init__(self, executable: Path, environment: dict, *, cwd=None):
        self.process = subprocess.Popen([str(executable)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, text=True, encoding="utf-8", env=environment, cwd=cwd,
                                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.messages = []
        self._queue = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()
        self._stderr = []
        threading.Thread(target=lambda: self._stderr.extend(self.process.stderr), daemon=True).start()

    def _read(self):
        for line in self.process.stdout:
            if line.strip().startswith("{"):
                self._queue.put(json.loads(line))
        self._queue.put(None)

    def _next(self, timeout: float) -> dict:
        try:
            message = self._queue.get(timeout=timeout)
        except queue.Empty:
            raise TimeoutError("runtime did not answer in time") from None
        if message is None:
            raise RuntimeError(f"runtime exited early: {''.join(self._stderr)}")
        self.messages.append(message)
        return message

    def send(self, request_id: str, command: str, payload=None):
        self.process.stdin.write(json.dumps({"id": request_id, "command": command, "payload": payload or {}},
                                            ensure_ascii=False) + "\n")
        self.process.stdin.flush()

    def request(self, request_id: str, command: str, payload=None, timeout: float = 40) -> dict:
        self.send(request_id, command, payload)
        return self.response(request_id, timeout)

    def response(self, request_id: str, timeout: float = 40) -> dict:
        for message in self.messages:
            if message.get("type") == "response" and message.get("id") == request_id:
                return message
        while True:
            message = self._next(timeout)
            if message.get("type") == "response" and message.get("id") == request_id:
                return message

    def close(self):
        self.process.stdin.close()
        returncode = self.process.wait(timeout=40)
        while (message := self._queue.get(timeout=5)) is not None:
            self.messages.append(message)
        if returncode:
            raise RuntimeError(f"runtime exited with {returncode}: {''.join(self._stderr)}")


def assert_protected(directory: Path, secret: str):
    stored = (directory / "notification_settings.json").read_text(encoding="utf-8")
    assert secret not in stored
    if IS_MACOS:
        assert '"keychain:email_password"' in stored, stored
        account = keychain_account(json.loads(stored)["keychain_version"])
        assert keychain_item_exists(account), "notification secret is missing from the keychain"
    else:
        assert "dpapi:" in stored


def check_recovery_and_secrets(executable: Path, home: str):
    directory = data_directory(home)
    journal = OrderJournal(directory / "orders.sqlite3")
    intent = OrderIntent.from_config(CONFIG, "G101", "二等座", "alternate")
    journal.begin("offline-test", intent, CONFIG)
    journal.record(intent, OrderResult("pending_payment", order_id="TEST123", evidence={"matched": True}))
    since = journal.pending_payment_since(intent.intent_id)
    assert journal.claim_payment_urgent(intent.intent_id, "TEST123")
    environment = isolated_environment(home)
    previous_account = None
    for restart in (False, True):
        session = RuntimeSession(executable, environment)
        status = session.request("status", "notificationStatus")
        assert status["result"] == {}
        disabled = session.request("disabled", "testNotification")["result"]
        assert len(disabled) == 9 and all(item["status"] == "disabled" for item in disabled.values())
        state = session.request("state", "stopMonitor")
        assert state["ok"] is True
        order = state["result"]["order"]
        assert order["stage"] == "alternate_pending_payment" and order["order_id"] == "TEST123"
        assert order["recovery_required"] is True
        config = session.request("config", "loadConfig")
        assert config["ok"] is True
        assert config["result"]["request_mode"] == "conservative"
        assert config["result"]["query_priority"] == "reliability"
        secret = "rotated-secret" if restart else "runtime-secret"
        prefs = session.request("prefs", "savePreferences",
                                {"theme": "dark", "notification_settings": {"email_password": secret}})
        assert prefs["ok"] is True, prefs
        assert prefs["result"]["notification_settings"]["email_password"] == ""
        assert prefs["result"]["notification_settings"]["email_password_configured"] is True
        assert_protected(directory, secret)
        if IS_MACOS:
            saved = json.loads((directory / "notification_settings.json").read_text(encoding="utf-8"))
            account = keychain_account(saved["keychain_version"])
            if previous_account:
                assert previous_account != account and not keychain_item_exists(previous_account)
            previous_account = account
        start = session.request("start", "startMonitor", {"config": CONFIG, "confirmed": True})
        clear = session.request("clear", "clearLocalData", {"confirmed": True})
        assert start["ok"] is False and clear["ok"] is False
        session.close()
        assert not (directory / "chrome_profile_12306").exists()
        assert journal.pending()["result"]["order_id"] == "TEST123"
        assert journal.pending_payment_since(intent.intent_id) == since
        assert not journal.claim_payment_urgent(intent.intent_id, "TEST123")
        assert secret not in json.dumps(session.messages)
    return directory, environment


def check_unreadable_secret(executable: Path, directory: Path, environment: dict):
    """An unreadable secret disables notifications without hiding the durable order."""
    preferences_path = directory / "notification_settings.json"
    damaged = json.loads(preferences_path.read_text(encoding="utf-8"))
    damaged.update(email_enabled=True, email_user="fixture", email_to="fixture",
                   email_smtp_host="127.0.0.1", email_smtp_port=1)
    if IS_MACOS:
        # The file still names the keychain slot, but the item is gone.
        account = keychain_account(damaged["keychain_version"])
        subprocess.run(["security", "delete-generic-password", "-s", KEYCHAIN_SERVICE, "-a", account,
                        os.environ["RAILWATCH_TEST_KEYCHAIN"]],
                       check=True, capture_output=True)
    else:
        damaged.update(email_password="dpapi:YWJj")
    preferences_path.write_text(json.dumps(damaged), encoding="utf-8")
    session = RuntimeSession(executable, environment)
    delivery = session.request("damaged", "testNotification")["result"]["email"]
    assert delivery["status"] == ("not_configured" if IS_MACOS else "not_sent"), delivery
    assert delivery["sent_at"] is None
    state = session.request("state", "stopMonitor")
    prefs = session.request("prefs", "loadPreferences")
    session.close()
    assert state["ok"] is True and prefs["ok"] is True
    assert state["result"]["order"]["order_id"] == "TEST123"
    assert state["result"]["order"]["recovery_required"] is True
    assert prefs["result"]["notification_settings"]["email_enabled"] is True
    assert prefs["result"]["notification_settings"]["email_password"] == ""
    assert "dpapi:" not in json.dumps(session.messages)
    assert json.loads(preferences_path.read_text(encoding="utf-8")) == damaged


def check_loopback_delivery(executable: Path, home: str):
    """Use an ephemeral loopback-only TLS peer. The trust anchor is private to this child."""
    received = []
    pending, release = threading.Event(), threading.Event()

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            if len(received) == 2:
                pending.set()
                release.wait(6)
            self.send_response(204)
            self.end_headers()

        def log_message(self, *_):
            pass

    config, key, cert = (Path(home) / name for name in ("tls.cnf", "key.pem", "cert.pem"))
    config.write_text("[req]\ndistinguished_name=dn\nx509_extensions=ext\n[dn]\n[ext]\n"
                      "subjectAltName=IP:127.0.0.1\n", encoding="ascii")
    # Some Windows OpenSSL builds cannot decode a Chinese profile path in argv.
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-config", config.name, "-subj", "/CN=localhost", "-keyout", key.name, "-out", cert.name],
                   cwd=home, check=True, capture_output=True)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as server:
        server.socket = context.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        env = dict(isolated_environment(home), NO_PROXY="127.0.0.1", SSL_CERT_FILE=cert.name)
        session = RuntimeSession(executable, env, cwd=home)
        try:
            url = f"https://127.0.0.1:{server.server_port}/fixture"
            assert session.request("missing", "savePreferences", {"notification_settings": {
                "custom_webhook_enabled": True}})["ok"]
            missing = session.request("no-url", "testNotification")["result"]
            assert missing["custom_webhook"]["status"] == "not_configured" and not received
            result = session.request("enable", "savePreferences", {"notification_settings": {
                "custom_webhook_enabled": True, "custom_webhook_url": url, "event_channels": {"payment": []}}})
            assert result["ok"] and url not in json.dumps(result)
            enabled = session.request("positive", "testNotification")["result"]
            assert enabled["custom_webhook"]["status"] == "success", enabled
            assert len(received) == 1
            # Hold the response after the second explicit request has left the runtime.
            session.send("late", "testNotification")
            assert pending.wait(5), "loopback receiver did not receive the second test"
            assert session.request("off", "savePreferences", {"notification_settings": {
                "custom_webhook_enabled": False, "custom_webhook_url": None}})["ok"]
            release.set()
            assert session.response("late")["result"]["custom_webhook"]["status"] == "cancelled"
            assert session.request("retired", "notificationStatus")["result"] == {}
            disabled = session.request("negative", "testNotification")["result"]
            assert disabled["custom_webhook"]["status"] == "disabled"
            assert len(received) == 2
            for body in received:
                assert body["title"] == "RailWatch 测试通知"
                assert set(body) == {"source", "title", "message", "urgent", "sent_at"}
            assert url not in json.dumps(session.messages)
        finally:
            release.set()
            session.close()
            server.shutdown()


def check_clear_removes_secrets(executable: Path, non_ascii: bool = False):
    """Without an unfinished order, clearing local data also removes stored secrets."""
    # The profile path is canonical: the clear guard rejects aliased paths such as /var -> /private/var.
    with temporary_profile("railwatch-runtime-clear-", non_ascii) as home:
        directory = data_directory(home)
        session = RuntimeSession(executable, isolated_environment(home))
        prefs = session.request("prefs", "savePreferences", {"notification_settings": {"email_password": "clear-secret"}})
        assert prefs["ok"] is True, prefs
        assert_protected(directory, "clear-secret")
        clear = session.request("clear", "clearLocalData", {"confirmed": True})
        session.close()
        assert clear["ok"] is True and clear["result"]["cleared"] is True, clear
        assert clear["result"]["warning"] == "", clear
        assert not (directory / "notification_settings.json").exists()
        if IS_MACOS:
            assert not keychain_item_exists(), "clearing local data left the keychain item behind"
        restored = RuntimeSession(executable, isolated_environment(home))
        try:
            loaded = restored.request("restored", "loadPreferences")["result"]["notification_settings"]
            assert not loaded["email_password_configured"] and not loaded["email_password"]
            assert restored.request("empty", "testNotification")["result"]["email"]["status"] == "disabled"
        finally:
            restored.close()


def main():
    parser = argparse.ArgumentParser(description="Smoke the packaged Python runtime.")
    parser.add_argument("--exe", type=Path, default=default_executable(), help="runtime executable to test")
    parser.add_argument("--non-ascii-profile", action="store_true",
                        help="keep the data, and on Windows a copy of the runtime, under a Chinese-named folder with a space")
    arguments = parser.parse_args()
    executable = arguments.exe.resolve()
    non_ascii = arguments.non_ascii_profile
    if not executable.is_file():
        raise RuntimeError(f"Runtime not found at {executable}; build it with npm run build:runtime first")
    with temporary_profile("railwatch-runtime-orders-", non_ascii) as home:
        if non_ascii and sys.platform == "win32":
            executable = install_under_profile(executable, executable.parent, home)
        directory, environment = check_recovery_and_secrets(executable, home)
        check_unreadable_secret(executable, directory, environment)
        with temporary_profile("railwatch-loopback-", non_ascii) as peer:
            check_loopback_delivery(executable, peer)
        check_clear_removes_secrets(executable, non_ascii)
    protection = "keychain" if IS_MACOS else "DPAPI"
    print(f"Packaged runtime {executable}: restart recovery, {protection} protection, unreadable-secret fallback, "
          "duplicate-start and clear-data guards, and secret cleanup passed. Two loopback HTTPS tests "
          "including one late response, zero external sends.")


if __name__ == "__main__":
    main()
