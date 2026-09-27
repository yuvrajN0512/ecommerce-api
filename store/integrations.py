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
