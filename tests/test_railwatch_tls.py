"""TLS trust-store tests for 12306 HTTPS requests without network access."""

from __future__ import annotations

import builtins
import importlib.util
import io
import json
import ssl
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from gui_12306_0 import STATION_JS_URL, StationCodeResolver
from railwatch_sale_times import fetch_schedules
from railwatch_system import _probe_http
from railwatch_time import ServerTimeSync
from railwatch_tls import create_https_context

ROOT = Path(__file__).resolve().parents[1]
STATION_SOURCE = "var station_names ='@bjb|北京北|VAP|beijingbei|bjb|0';"


class RailWatchTlsTests(unittest.TestCase):
    def test_create_https_context_keeps_strict_verification_and_appends_certifi(self):
        context = create_https_context()
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        self.assertTrue(bool(context.verify_flags & ssl.VERIFY_X509_STRICT))

        if importlib.util.find_spec("certifi") is not None:
            import certifi

            self.assertIn("CFCA EV ROOT", certifi.contents())
            # Simulate a Windows machine whose local registry store lacks cached AuthRoot CAs.
            empty_store = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            empty_store.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN | ssl.VERIFY_X509_STRICT
            self.assertEqual(empty_store.cert_store_stats()["x509_ca"], 0)
            with patch("railwatch_tls.ssl.create_default_context", return_value=empty_store) as make_default:
                combined = create_https_context()
            make_default.assert_called_once_with()
            self.assertIs(combined, empty_store)
            self.assertGreater(combined.cert_store_stats()["x509_ca"], 0)

    def test_create_https_context_falls_back_gracefully_without_certifi(self):
        real_import = builtins.__import__

        def missing_certifi(name, *args, **kwargs):
            if name == "certifi":
                raise ImportError("certifi unavailable")
            return real_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=missing_certifi):
            context = create_https_context()
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)

    def test_station_download_passes_tls_context_to_urlopen(self):
        sentinel = object()
        with tempfile.TemporaryDirectory() as directory, \
                patch("gui_12306_0.create_https_context", return_value=sentinel) as make_ctx, \
                patch("gui_12306_0.urllib.request.urlopen",
                      return_value=io.BytesIO(STATION_SOURCE.encode("utf-8"))) as fetch:
            names = StationCodeResolver(directory).load()
        self.assertEqual(names, {"北京北": "VAP"})
        make_ctx.assert_called_once_with()
        fetch.assert_called_once_with(STATION_JS_URL, timeout=20, context=sentinel)

    def test_other_12306_urllib_callers_pass_tls_context(self):
        sentinel = object()

        sale_payload = json.dumps({
            "status": True,
            "data": [{
                "station_name": "北京",
                "station_telecode": "BJP",
                "sale_time": "1000",
                "start_date": "20100101",
                "stop_date": "20991231",
            }],
        }).encode("utf-8")
        with patch("railwatch_sale_times.create_https_context", return_value=sentinel), \
                patch("railwatch_sale_times.urllib.request.urlopen",
                      return_value=io.BytesIO(sale_payload)) as fetch_sale:
            schedules = fetch_schedules()
        self.assertEqual(len(schedules), 1)
        self.assertIs(fetch_sale.call_args.kwargs["context"], sentinel)

        time_response = Mock()
        time_response.headers = {"Date": "Tue, 09 Jun 2026 00:30:00 GMT"}
        time_response.__enter__ = Mock(return_value=time_response)
        time_response.__exit__ = Mock(return_value=False)
        with patch("railwatch_time.create_https_context", return_value=sentinel), \
                patch("railwatch_time.urllib.request.urlopen", return_value=time_response) as fetch_time:
            ServerTimeSync().sync(force=True)
        self.assertIs(fetch_time.call_args.kwargs["context"], sentinel)

        probe_response = Mock(status=200)
        probe_response.__enter__ = Mock(return_value=probe_response)
        probe_response.__exit__ = Mock(return_value=False)
        with patch("railwatch_system.create_https_context", return_value=sentinel), \
                patch("railwatch_system.urllib.request.urlopen", return_value=probe_response) as fetch_probe:
            self.assertTrue(_probe_http("https://kyfw.12306.cn/otn/resources/login.html"))
        self.assertIs(fetch_probe.call_args.kwargs["context"], sentinel)

    def test_runtime_spec_requires_certifi_bundle(self):
        spec = (ROOT / "RailWatch_runtime.spec").read_text(encoding="utf-8")
        self.assertIn('"certifi/cacert.pem"', spec)


if __name__ == "__main__":
    unittest.main()
