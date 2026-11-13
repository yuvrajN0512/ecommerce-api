"""Small, testable clients for the selected payment and courier providers."""

import base64
import hashlib
import hmac
import json
import os
from html import escape
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from rest_framework.exceptions import APIException


BREVO_ENDPOINT = "https://api.brevo.com/v3/smtp/email"
EMAIL_SUBJECTS = {
    "order_placed": "Order {number} confirmed",
    "payment_received": "Payment received for order {number}",
    "order_shipped": "Order {number} has shipped",
    "order_delivered": "Order {number} has been delivered",
    "order_cancelled": "Order {number} has been cancelled",
    "refund_processed": "Refund processed for order {number}",
    # Fulfilment. These follow a parcel rather than the order as a whole, which
    # is why an order with two boxes can raise the same one twice over its life
    # and the outbox's unique constraint keeps it to one message.
    "tracking_assigned": "Tracking for order {number}",
    "order_out_for_delivery": "Order {number} is out for delivery",
    "order_delivery_failed": "We could not deliver order {number}",
    "order_delayed": "Order {number} is running late",
}


class ProviderUnavailable(APIException):
    status_code = 503
    default_detail = "The provider is temporarily unavailable. Please try again."


def _request(url, body=None, headers=None):
    request = Request(url, data=body, headers=headers or {}, method="POST" if body is not None else "GET")
    try:
        with urlopen(request, timeout=12) as response:
            return json.load(response)
    except (HTTPError, URLError, ValueError, TimeoutError) as exc:
        raise ProviderUnavailable() from exc


def razorpay_keys():
    key = os.getenv("RAZORPAY_KEY_ID", "").strip()
    secret = os.getenv("RAZORPAY_KEY_SECRET", "").strip()
    if not key or not secret:
        raise ProviderUnavailable("Razorpay test or live keys are not configured.")
    return key, secret


def razorpay_request(path, payload=None):
    key, secret = razorpay_keys()
    credential = base64.b64encode(f"{key}:{secret}".encode()).decode()
    headers = {"Authorization": f"Basic {credential}", "Accept": "application/json"}
    body = None
    if payload is not None:
        body = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    return _request(f"https://api.razorpay.com/v1/{path}", body, headers)


def create_razorpay_order(order):
    data = razorpay_request("orders", {"amount": order.total_paise, "currency": "INR", "receipt": order.number, "notes": {"yuvii_order": order.number}})
    if not isinstance(data, dict) or not data.get("id") or data.get("amount") != order.total_paise or data.get("currency") != "INR":
        raise ProviderUnavailable("Razorpay returned an invalid order response.")
    return data["id"]


def fetch_razorpay_payment(payment_id):
    if not payment_id.startswith("pay_") or len(payment_id) > 100:
        raise ProviderUnavailable("Invalid payment reference.")
    return razorpay_request(f"payments/{payment_id}")


def fetch_razorpay_order(order_id):
    if not order_id.startswith("order_") or len(order_id) > 100:
        raise ProviderUnavailable("Invalid Razorpay order reference.")
    return razorpay_request(f"orders/{order_id}")


def fetch_razorpay_order_payments(order_id):
    if not order_id.startswith("order_") or len(order_id) > 100:
        raise ProviderUnavailable("Invalid Razorpay order reference.")
    data = razorpay_request(f"orders/{order_id}/payments")
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise ProviderUnavailable("Razorpay returned an invalid payment list.")
    return data["items"]


def refund_razorpay_payment(payment_id, amount_paise, receipt):
    data = razorpay_request(f"payments/{payment_id}/refund", {"amount": amount_paise, "speed": "normal", "receipt": receipt})
    if not isinstance(data, dict) or not data.get("id") or data.get("amount") != amount_paise:
        raise ProviderUnavailable("Razorpay did not confirm the refund request.")
    return data


def verify_payment_signature(order_id, payment_id, signature):
    _, secret = razorpay_keys()
    expected = hmac.new(secret.encode(), f"{order_id}|{payment_id}".encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def verify_webhook_signature(raw_body, signature):
    secret = os.getenv("RAZORPAY_WEBHOOK_SECRET", "").strip()
    if not secret:
        raise ProviderUnavailable("Razorpay webhook secret is not configured.")
    expected = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def brevo_configured():
    return bool(os.getenv("BREVO_API_KEY", "").strip() and os.getenv("BREVO_SENDER_EMAIL", "").strip())


def _brevo_sender():
    """Who the mail comes from.

    Brevo rejects a sender address that has not been verified in the account, so
    the address is configuration rather than a constant; the store name falls
    back to the shop's own so a half-filled .env still sends something sensible.
    """
    return {
        "email": os.getenv("BREVO_SENDER_EMAIL", "").strip(),
        "name": os.getenv("BREVO_SENDER_NAME", "3D Evolution").strip(),
    }


def send_order_email(order, event_type):
    """Send one order notification. Returns Brevo's message id.

    Raises ProviderUnavailable when the API cannot be reached, which leaves the
    event pending so the next pass retries it rather than losing it.
    """
    key = os.getenv("BREVO_API_KEY", "").strip()
    sender = _brevo_sender()
    if not key or not sender["email"]:
        raise ProviderUnavailable()
    subject = EMAIL_SUBJECTS.get(event_type, "About your 3D Evolution order {number}")
    payload = {
        "sender": sender,
        "to": [{"email": order.email, "name": order.guest_name or None}],
        "subject": subject.format(number=order.number),
        "htmlContent": _order_email_html(order, event_type),
    }
    body = json.dumps(payload).encode()
    headers = {"api-key": key, "content-type": "application/json", "accept": "application/json"}
    response = _request(BREVO_ENDPOINT, body, headers)
    message_id = response.get("messageId") if isinstance(response, dict) else None
    if not isinstance(message_id, str) or not message_id.strip():
        raise ProviderUnavailable("Brevo did not confirm the email request.")
    return message_id


def _order_email_html(order, event_type):
    """A plain, self-contained order email.

    No external stylesheet and no images: mail clients strip both, and an order
    confirmation has to be readable in the ones that strip the most.
    """
    lines = "".join(
        f"<tr><td style='padding:6px 0'>{escape(item.name)}"
        f"{' &middot; ' + escape(item.option_label) if item.option_label else ''}"
        f" &times; {item.quantity}</td>"
        f"<td style='padding:6px 0;text-align:right'>&#8377;{item.line_total_paise / 100:,.2f}</td></tr>"
        for item in order.items.all()
    )
    headline = {
        "order_placed": "Thank you for your order.",
        "payment_received": "We have received your payment.",
        "order_shipped": "Your order has been dispatched.",
        "order_delivered": "Your order has been delivered.",
        "order_cancelled": "Your order has been cancelled.",
        "refund_processed": "Your refund has been issued.",
        "tracking_assigned": "Your order can now be tracked.",
        "order_out_for_delivery": "Your order is out for delivery today.",
        "order_delivery_failed": "We tried to deliver your order.",
        "order_delayed": "Your order is taking longer than we said.",
    }.get(event_type, "An update on your order.")
    # Every message about a parcel in motion carries the number, because the
    # first question a customer asks any of them is "where is it".
    tracking = (
        f"<p>Tracking number: <strong>{escape(order.tracking_number)}</strong></p>"
        if order.tracking_number and event_type in {
            "order_shipped", "tracking_assigned", "order_out_for_delivery",
            "order_delivery_failed", "order_delayed",
        } else ""
    )
    if event_type == "order_delivery_failed":
        tracking += ("<p>Nobody was available, so the courier will try again. "
                     "There is nothing you need to do.</p>")
    if event_type == "order_delayed" and order.estimated_delivery_date:
        tracking += (f"<p>We expected it with you by "
                     f"{escape(order.estimated_delivery_date.strftime('%d %B'))}. "
                     "We are sorry it is late and are chasing the courier.</p>")
    if (event_type == "order_placed" and order.payment_method == "manual"
            and order.payment_status == "pending"):
        tracking += ("<p>You chose to pay later. Our team will call or message you on "
                     f"{escape(order.mobile)} to collect payment before dispatch.</p>")
    return f"""<div style="font-family:Arial,Helvetica,sans-serif;color:#1a1a1a;max-width:560px">
  <h1 style="font-size:20px;margin:0 0 6px">{headline}</h1>
  <p style="margin:0 0 18px;color:#555">Order <strong>{escape(order.number)}</strong></p>
  {tracking}
  <table style="width:100%;border-collapse:collapse;font-size:14px">{lines}
    <tr><td style="padding:10px 0;border-top:1px solid #ddd">Delivery</td>
        <td style="padding:10px 0;border-top:1px solid #ddd;text-align:right">&#8377;{order.shipping_paise / 100:,.2f}</td></tr>
    <tr><td style="padding:6px 0;font-weight:bold">Total</td>
        <td style="padding:6px 0;text-align:right;font-weight:bold">&#8377;{order.total_paise / 100:,.2f}</td></tr>
  </table>
  <p style="margin:18px 0 0;color:#555;font-size:13px">
    {escape(order.street_address)}, {escape(order.city)}, {escape(order.state)} {escape(order.pincode)}
  </p>
</div>"""
