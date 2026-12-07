"""Exercise Selenium's actual HTTP transport against loopback fixtures."""

import json
import os
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib import request

from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.driver_finder import SeleniumManager

from railwatch_bridge import RailWatchBridge, _LoopbackChromeService


@contextmanager
def local_endpoint(*, proxy=False, disconnect_on_shutdown=False):
    calls = []
    ready = True

    class Handler(BaseHTTPRequestHandler):
        def reply(self):
            nonlocal ready
            length = int(self.headers.get("Content-Length", 0))
            payload = json.loads(self.rfile.read(length)) if length else None
            calls.append((self.command, self.path, payload))
            if proxy:
                self.send_error(502)
                return

            value = None
            if self.path == "/status":
                value = {"ready": ready}
            elif self.path == "/session":
                value = {"sessionId": "local-fixture", "capabilities": {}}
            elif self.path == "/shutdown":
                ready = False
                if disconnect_on_shutdown:
                    self.close_connection = True
                    return

            data = json.dumps({"value": value}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_DELETE = reply

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        worker.start()
        try:
            yield server.server_port, calls
        finally:
            server.shutdown()
            worker.join()


def running_process_mock():
    process = Mock()
    process.poll.return_value = None

    def terminate():
        process.poll.return_value = 0

    process.terminate.side_effect = terminate
    return process


class WebDriverProxyTests(TestCase):
    def assert_local_driver_transport(self, *, use_environment_proxy, specified_driver):
        with local_endpoint() as (driver_port, driver_calls), local_endpoint(proxy=True) as (proxy_port, proxy_calls), \
                TemporaryDirectory() as directory:
            proxy_url = f"http://127.0.0.1:{proxy_port}"
            env = {key: value for key, value in os.environ.items()
                   if not key.lower().endswith("_proxy") and key.upper() != "SE_CHROMEDRIVER"}
            if use_environment_proxy:
                env["HTTP_PROXY"] = proxy_url
                env["NO_PROXY"] = "user-excluded.invalid"
            system_proxy = {"http": proxy_url, "https": proxy_url}

            def configured_proxies():
                # CPython's Windows and macOS proxy lookup uses this fallback.
                return request.getproxies_environment() or system_proxy

            def bypass_proxy(host):
                return request.proxy_bypass_environment(host, configured_proxies())

            executable = Path(directory) / "fixture-chromedriver"
            executable.touch()
            bridge = RailWatchBridge(data_dir=directory)
            bridge.chromedriver_path = str(executable if specified_driver else executable.with_name("missing"))

            def start_process(service, path):
                self.assertEqual(path, str(executable))
                service.port = driver_port
                service.process = running_process_mock()

            with patch.dict(os.environ, env, clear=True), patch.object(request, "_opener", None), \
                    patch.object(request, "getproxies", side_effect=configured_proxies), \
                    patch.object(request, "proxy_bypass", side_effect=bypass_proxy), \
                    patch.object(Service, "_start_process", start_process), \
                    patch.object(SeleniumManager, "binary_paths", return_value={
                        "driver_path": str(executable), "browser_path": str(executable),
                    }) as manager:
                before_environment = dict(os.environ)
                before_proxies = request.getproxies()
                driver = bridge._launch_chrome(webdriver.ChromeOptions())
                driver.quit()
                self.assertEqual(dict(os.environ), before_environment)
                self.assertEqual(request.getproxies(), before_proxies)
                self.assertEqual(manager.call_count, 0 if specified_driver else 1)

            self.assertEqual(proxy_calls, [])
            self.assertEqual([(method, path) for method, path, _ in driver_calls], [
                ("GET", "/status"),
                ("POST", "/session"),
                ("DELETE", "/session/local-fixture"),
                ("GET", "/shutdown"),
                ("GET", "/status"),
            ])
            self.assertNotIn("proxy", driver_calls[1][2]["capabilities"]["alwaysMatch"])

    def test_local_commands_bypass_environment_proxy(self):
        self.assert_local_driver_transport(use_environment_proxy=True, specified_driver=True)

    def test_local_shutdown_preserves_system_proxy_when_using_selenium_manager(self):
        self.assert_local_driver_transport(use_environment_proxy=False, specified_driver=False)

    def test_local_shutdown_disconnect_still_terminates_service(self):
        with local_endpoint(disconnect_on_shutdown=True) as (port, calls):
            service = _LoopbackChromeService()
            service.port = port
            process = running_process_mock()
            with patch.object(service, "process", process, create=True):
                service.stop()

        self.assertEqual(calls, [("GET", "/shutdown", None)])
        process.terminate.assert_called_once_with()
        self.assertEqual(process.poll(), 0)

    def test_local_shutdown_timeout_still_terminates_service(self):
        service = _LoopbackChromeService()
        process = running_process_mock()
        opener = Mock()
        opener.open.side_effect = TimeoutError("local shutdown timeout")
        with (
            patch.object(service, "process", process, create=True),
            patch("railwatch_bridge.build_opener", return_value=opener),
        ):
            service.stop()

        opener.open.assert_called_once_with(f"{service.service_url}/shutdown", timeout=5)
        process.terminate.assert_called_once_with()
        self.assertEqual(process.poll(), 0)
