import base64
import json
import os
import unittest
from email.mime.message import MIMEMessage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from unittest.mock import patch
from urllib.error import URLError
from urllib.parse import parse_qs, urlparse

from django import conf
from django.core.mail import EmailMessage, EmailMultiAlternatives

from msgraphbackend import MSGraphBackend


def setUpModule():
    if not conf.settings.configured:
        conf.settings.configure()


class GraphPayloadTests(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ, {"AZURE_FEDERATED_TOKEN_FILE": ""})
        environment.start()
        self.addCleanup(environment.stop)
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
        self.backend = MSGraphBackend(
            tenant_id="tenant",
            client_id="client",
            client_secret="secret",
            user_id="mailbox-id",
        )

    def test_send_uses_graph_json_and_preserves_sender_and_recipients(self):
        message = EmailMultiAlternatives(
            subject="Example",
            body="Plain text",
            from_email="Sender Name <sender@example.com>",
            to=["To Name <to@example.com>"],
            cc=["cc@example.com"],
            bcc=["bcc@example.com"],
            reply_to=["Reply Name <reply@example.com>"],
            alternatives=[("<p>HTML</p>", "text/html")],
        )
        message.attach("report.txt", "attachment text", "text/plain")

        self.assertTrue(self.backend._send(message))

        request = self.urlopen.call_args.args[0]
        self.assertEqual(request.get_header("Content-type"), "application/json")
        payload = json.loads(request.data)
        graph_message = payload["message"]
        self.assertEqual(
            graph_message["from"],
            {
                "emailAddress": {
                    "address": "sender@example.com",
                    "name": "Sender Name",
                }
            },
        )
        self.assertEqual(
            graph_message["body"], {"contentType": "HTML", "content": "<p>HTML</p>"}
        )
        self.assertEqual(
            graph_message["toRecipients"][0]["emailAddress"]["address"],
            "to@example.com",
        )
        self.assertEqual(
            graph_message["ccRecipients"][0]["emailAddress"]["address"],
            "cc@example.com",
        )
        self.assertEqual(
            graph_message["bccRecipients"][0]["emailAddress"]["address"],
            "bcc@example.com",
        )
        self.assertEqual(
            graph_message["replyTo"][0]["emailAddress"]["address"], "reply@example.com"
        )
        self.assertEqual(
            graph_message["attachments"][0],
            {
                "@odata.type": "#microsoft.graph.fileAttachment",
                "name": "report.txt",
                "contentType": "text/plain",
                "contentBytes": base64.b64encode(b"attachment text").decode("ascii"),
            },
        )
        self.assertIs(payload["saveToSentItems"], True)

    def test_text_message_uses_text_content_type(self):
        message = EmailMultiAlternatives(
            subject="Example",
            body="Plain text",
            from_email="sender@example.com",
            to=["to@example.com"],
        )
        payload = json.loads(self.backend._to_graph_json(message))
        self.assertEqual(
            payload["message"]["body"],
            {"contentType": "Text", "content": "Plain text"},
        )

    def test_mailbox_lookup_uses_address_not_display_name(self):
        self.backend.user_id = None
        self.urlopen.return_value.read.return_value = b'{"value": [{"id": "mailbox"}]}'
        message = EmailMessage(
            "Subject",
            "Body",
            "Sender Name <sender@example.com>",
            ["to@example.com"],
        )

        self.assertEqual(self.backend.send_messages([message]), 1)

        lookup, send = self.urlopen.call_args_list[-2:]
        query = parse_qs(urlparse(lookup.args[0].full_url).query)
        self.assertEqual(
            query["$filter"], ["proxyAddresses/any(x:x eq 'smtp:sender@example.com')"]
        )
        self.assertTrue(send.args[0].full_url.endswith("/users/mailbox/sendMail"))

    def test_binary_and_nested_mime_attachments(self):
        message = EmailMessage(
            "Subject", "Body", "sender@example.com", ["to@example.com"]
        )
        message.attach("binary.bin", b"\x00\xff", "application/octet-stream")
        nested = MIMEMessage(MIMEText("Forwarded message"))
        nested.add_header("Content-Disposition", "attachment", filename="message.eml")
        message.attach(nested)
        forwarded = EmailMessage(
            "Forwarded", "Forwarded body", "original@example.com", ["to@example.com"]
        )
        message.attach("forwarded.eml", forwarded, "message/rfc822")

        attachments = json.loads(self.backend._to_graph_json(message))["message"][
            "attachments"
        ]
        self.assertEqual(base64.b64decode(attachments[0]["contentBytes"]), b"\x00\xff")
        self.assertEqual(attachments[1]["name"], "message.eml")
        self.assertEqual(attachments[1]["contentType"], "message/rfc822")
        self.assertEqual(
            base64.b64decode(attachments[1]["contentBytes"]),
            nested.get_payload()[0].as_bytes(),
        )
        forwarded_bytes = base64.b64decode(attachments[2]["contentBytes"])
        self.assertIn(b"Forwarded body", forwarded_bytes)
        self.assertIn(b"Subject: Forwarded", forwarded_bytes)

    def test_multipart_attachment_keeps_boundary_and_content(self):
        message = EmailMessage(
            "Subject", "Body", "sender@example.com", ["to@example.com"]
        )
        multipart = MIMEMultipart()
        multipart.add_header("Content-Disposition", "attachment", filename="parts.mime")
        multipart.attach(MIMEText("Included part"))
        message.attach(multipart)

        attachment = json.loads(self.backend._to_graph_json(message))["message"][
            "attachments"
        ][0]
        self.assertIn("boundary=", attachment["contentType"])
        self.assertIn(b"Included part", base64.b64decode(attachment["contentBytes"]))

    def test_no_recipients_skips_send_and_cc_only_sends(self):
        message = EmailMessage("Subject", "Body", "sender@example.com")
        self.urlopen.reset_mock()
        self.assertEqual(self.backend.send_messages([message]), 0)
        self.urlopen.assert_not_called()
        message.cc = ["cc@example.com"]
        self.assertEqual(self.backend.send_messages([message]), 1)

    def test_send_failure_is_not_counted_when_silent(self):
        message = EmailMessage(
            "Subject", "Body", "sender@example.com", ["to@example.com"]
        )
        self.backend.fail_silently = True
        self.urlopen.side_effect = URLError("unavailable")
        with self.assertLogs("msgraphbackend", level="ERROR"):
            self.assertEqual(self.backend.send_messages([message]), 0)

    def test_send_failure_raises_when_not_silent(self):
        message = EmailMessage(
            "Subject", "Body", "sender@example.com", ["to@example.com"]
        )
        self.urlopen.side_effect = URLError("unavailable")
        with self.assertRaises(URLError):
            self.backend.send_messages([message])


if __name__ == "__main__":
    unittest.main()
