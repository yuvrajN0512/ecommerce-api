"""Focused tests for provider request construction without contacting providers."""

import json
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from .integrations import BREVO_ENDPOINT, ProviderUnavailable, brevo_configured, send_order_email


class BrevoOrderEmailTests(SimpleTestCase):
    def setUp(self):
        self.order = SimpleNamespace(
            number="YV-123", email="buyer@example.com", guest_name="Buyer",
            shipping_paise=5000, total_paise=15000,
            street_address="12 Main Street", city="Chennai", state="Tamil Nadu",
            pincode="600001", tracking_number="", mobile="9876543210",
            payment_method="online", payment_status="paid",
            items=SimpleNamespace(all=lambda: [SimpleNamespace(
                name="Printer", option_label="Black", quantity=1,
                line_total_paise=10000,
            )]),
        )
        self.credentials = {
            "BREVO_API_KEY": "test-api-key",
            "BREVO_SENDER_EMAIL": "orders@example.com",
            "BREVO_SENDER_NAME": "3D Evolution",
        }

    def test_sender_email_and_key_are_required_before_draining_queue(self):
        with patch.dict("os.environ", self.credentials):
            self.assertTrue(brevo_configured())
        with patch.dict("os.environ", {**self.credentials, "BREVO_SENDER_EMAIL": ""}):
            self.assertFalse(brevo_configured())
        with patch.dict("os.environ", {**self.credentials, "BREVO_API_KEY": ""}):
            self.assertFalse(brevo_configured())

    def test_each_order_event_uses_brevo_endpoint_and_subject(self):
        subjects = {
            "order_placed": "Order YV-123 confirmed",
            "payment_received": "Payment received for order YV-123",
            "order_shipped": "Order YV-123 has shipped",
            "order_delivered": "Order YV-123 has been delivered",
            "order_cancelled": "Order YV-123 has been cancelled",
            "refund_processed": "Refund processed for order YV-123",
        }
        with patch.dict("os.environ", self.credentials), patch(
            "store.integrations._request", return_value={"messageId": "brevo-message-id"}
        ) as request:
            for event_type, subject in subjects.items():
                with self.subTest(event_type=event_type):
                    self.assertEqual(send_order_email(self.order, event_type), "brevo-message-id")
                    url, body, headers = request.call_args.args
                    self.assertEqual(url, BREVO_ENDPOINT)
                    self.assertEqual(headers["api-key"], "test-api-key")
                    payload = json.loads(body)
                    self.assertEqual(payload["sender"], {"email": "orders@example.com", "name": "3D Evolution"})
                    self.assertEqual(payload["to"], [{"email": "buyer@example.com", "name": "Buyer"}])
                    self.assertEqual(payload["subject"], subject)
                    self.assertIn("Printer", payload["htmlContent"])

    def test_missing_provider_message_id_requires_review(self):
        with patch.dict("os.environ", self.credentials), patch(
            "store.integrations._request", return_value={}
        ):
            with self.assertRaises(ProviderUnavailable):
                send_order_email(self.order, "order_placed")

    def test_html_escapes_order_details(self):
        self.order.items = SimpleNamespace(all=lambda: [SimpleNamespace(
            name="<Printer>", option_label="Black & Red", quantity=1,
            line_total_paise=10000,
        )])
        self.order.street_address = "<script>alert(1)</script>"
        self.order.tracking_number = "AWB<123>"
        with patch.dict("os.environ", self.credentials), patch(
            "store.integrations._request", return_value={"messageId": "brevo-message-id"}
        ) as request:
            send_order_email(self.order, "order_shipped")
        html = json.loads(request.call_args.args[1])["htmlContent"]
        self.assertIn("&lt;Printer&gt;", html)
        self.assertIn("Black &amp; Red", html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)
        self.assertIn("AWB&lt;123&gt;", html)
        self.assertNotIn("<script>", html)
