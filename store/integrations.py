"""Small, testable clients for the selected payment and courier providers."""

import base64
import hashlib
import hmac
import json
import os
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from rest_framework.exceptions import APIException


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


def icarry_login():
    username = os.getenv("ICARRY_USERNAME", "").strip()
    key = os.getenv("ICARRY_API_KEY", "").strip()
    if not username or not key:
        raise ProviderUnavailable("iCarry API credentials are not configured.")
    data = _request("https://www.icarry.in/api_login", urlencode({"username": username, "key": key}).encode(), {"Content-Type": "application/x-www-form-urlencoded"})
    if not isinstance(data, dict) or not data.get("api_token"):
        raise ProviderUnavailable("iCarry authentication failed.")
    return data["api_token"]


def book_icarry_shipment(order, *, pickup_address_id, state_code, weight_grams, length_cm, width_cm, height_cm):
    token = icarry_login()
    fields = {
        "pickup_address_id": pickup_address_id,
        "client_order_id": order.number,
        "consignee[name]": order.guest_name,
        "consignee[mobile]": order.mobile,
        "consignee[address]": order.street_address,
        "consignee[city]": order.city,
        "consignee[pincode]": order.pincode,
        "consignee[state]": state_code,
        "consignee[country_code]": "IN",
        "parcel[type]": "COD" if order.payment_method == "cod" else "Prepaid",
        "parcel[value]": f"{order.total_paise / 100:.2f}",
        "parcel[currency]": "INR",
        "parcel[contents]": ", ".join(item.name for item in order.items.all())[:255],
        "parcel[weight][weight]": weight_grams,
        "parcel[weight][unit]": "gm",
        "parcel[dimensions][length]": length_cm,
        "parcel[dimensions][breadth]": width_cm,
        "parcel[dimensions][height]": height_cm,
        "parcel[dimensions][unit]": "cm",
    }
    url = f"https://www.icarry.in/api_add_shipment_surface&api_token={token}"
    data = _request(url, urlencode(fields).encode(), {"Content-Type": "application/x-www-form-urlencoded"})
    if not isinstance(data, dict) or not data.get("shipment_id"):
        raise ProviderUnavailable("iCarry did not confirm the shipment booking.")
    return data


# ---- Brevo transactional email -------------------------------------------
# Order notifications go out by email as well as WhatsApp. The two are separate
# channels on the same queue, so a failure on one never blocks the other.

BREVO_ENDPOINT = "https://api.brevo.com/v3/smtp/email"

EMAIL_SUBJECTS = {
    "order_placed": "Your 3D Evolution order {number}",
    "payment_received": "Payment received for order {number}",
    "order_shipped": "Order {number} is on its way",
    "order_delivered": "Order {number} has been delivered",
    "order_cancelled": "Order {number} was cancelled",
    "refund_processed": "Refund issued for order {number}",
}


def brevo_configured():
    return bool(os.getenv("BREVO_API_KEY", "").strip())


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
    return (_request(BREVO_ENDPOINT, body, headers) or {}).get("messageId", "")


def _order_email_html(order, event_type):
    """A plain, self-contained order email.

    No external stylesheet and no images: mail clients strip both, and an order
    confirmation has to be readable in the ones that strip the most.
    """
    lines = "".join(
        f"<tr><td style='padding:6px 0'>{item.name}"
        f"{' &middot; ' + item.option_label if item.option_label else ''}"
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
    }.get(event_type, "An update on your order.")
    tracking = (
        f"<p>Tracking number: <strong>{order.tracking_number}</strong></p>"
        if event_type == "order_shipped" and order.tracking_number else ""
    )
    return f"""<div style="font-family:Arial,Helvetica,sans-serif;color:#1a1a1a;max-width:560px">
  <h1 style="font-size:20px;margin:0 0 6px">{headline}</h1>
  <p style="margin:0 0 18px;color:#555">Order <strong>{order.number}</strong></p>
  {tracking}
  <table style="width:100%;border-collapse:collapse;font-size:14px">{lines}
    <tr><td style="padding:10px 0;border-top:1px solid #ddd">Delivery</td>
        <td style="padding:10px 0;border-top:1px solid #ddd;text-align:right">&#8377;{order.shipping_paise / 100:,.2f}</td></tr>
    <tr><td style="padding:6px 0;font-weight:bold">Total</td>
        <td style="padding:6px 0;text-align:right;font-weight:bold">&#8377;{order.total_paise / 100:,.2f}</td></tr>
  </table>
  <p style="margin:18px 0 0;color:#555;font-size:13px">
    {order.street_address}, {order.city}, {order.state} {order.pincode}
  </p>
</div>"""
