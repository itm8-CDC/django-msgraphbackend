import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs

from django import conf
from django.core.exceptions import ImproperlyConfigured
from django.test import override_settings

from msgraphbackend import CLIENT_ASSERTION_TYPE, MSGraphBackend


def setUpModule():
    if not conf.settings.configured:
        conf.settings.configure()


def assertion_provider():
    return " provider-token "


class FederatedCredentialTests(unittest.TestCase):
    def setUp(self):
        self.environment = patch.dict(os.environ, {"AZURE_FEDERATED_TOKEN_FILE": ""})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        urlopen = patch("msgraphbackend.urllib.request.urlopen")
        self.urlopen = urlopen.start()
        self.addCleanup(urlopen.stop)
        self.urlopen.return_value.read.return_value = json.dumps(
            {
                "token_type": "Bearer",
                "expires_in": 3600,
                "ext_expires_in": 3600,
                "access_token": "graph-token",
            }
        ).encode()

    def backend(self, **kwargs):
        return MSGraphBackend(tenant_id="tenant", client_id="client", **kwargs)

    def request_fields(self):
        return parse_qs(self.urlopen.call_args.args[0].data.decode())

    def test_secret_remains_supported(self):
        self.backend(client_secret="secret")
        fields = self.request_fields()
        self.assertEqual(fields["client_secret"], ["secret"])
        self.assertNotIn("client_assertion", fields)

    def test_provider_precedes_file_and_secret(self):
        self.backend(
            client_secret="secret",
            client_assertion_file="/missing",
            client_assertion_provider=assertion_provider,
        )
        fields = self.request_fields()
        self.assertEqual(fields["client_assertion"], ["provider-token"])
        self.assertEqual(fields["client_assertion_type"], [CLIENT_ASSERTION_TYPE])
        self.assertNotIn("client_secret", fields)

    @override_settings(
        MSGRAPH_CLIENT_ASSERTION_PROVIDER="test_federated_credentials.assertion_provider"
    )
    def test_dotted_provider_setting(self):
        self.backend()
        self.assertEqual(self.request_fields()["client_assertion"], ["provider-token"])

    def test_environment_file_is_reread_when_graph_token_expires(self):
        with tempfile.TemporaryDirectory() as directory:
            token_file = Path(directory) / "token"
            token_file.write_text("first\n", encoding="utf-8")
            with patch.dict(
                os.environ, {"AZURE_FEDERATED_TOKEN_FILE": str(token_file)}
            ):
                backend = self.backend(client_secret="secret")
                self.assertEqual(self.request_fields()["client_assertion"], ["first"])
                token_file.write_text("second\n", encoding="utf-8")
                backend.open()
                self.assertEqual(self.urlopen.call_count, 1)
                backend._token = None
                backend.open()
                self.assertEqual(self.request_fields()["client_assertion"], ["second"])

    def test_missing_credential_and_invalid_provider_are_rejected(self):
        with self.assertRaises(ImproperlyConfigured):
            self.backend()
        with self.assertRaises(ImproperlyConfigured):
            self.backend(client_assertion_provider=42)

    def test_empty_assertion_raises_or_logs_when_silent(self):
        with self.assertRaises(ValueError):
            self.backend(client_assertion_provider=lambda: " ")
        with self.assertLogs("msgraphbackend", level="ERROR"):
            backend = self.backend(
                client_assertion_provider=lambda: " ", fail_silently=True
            )
        self.assertIsNone(backend._token)
        self.urlopen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
