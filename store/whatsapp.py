"""Meta WhatsApp Cloud API sender for approved order-update templates."""

import json
import os
import re
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .integrations import ProviderUnavailable


def whatsapp_configured():
    """True when the account-level Meta settings are present.

    The per-event template is checked in send_template, because it varies by event.
    A worker uses this to wait rather than drain the queue into a failed state when
    the store owner has not finished setting WhatsApp up.
    """
    version = os.getenv("WHATSAPP_GRAPH_VERSION", "").strip()
    phone_id = os.getenv("WHATSAPP_PHONE_NUMBER_ID", "").strip()
    token = os.getenv("WHATSAPP_ACCESS_TOKEN", "").strip()
    return bool(re.fullmatch(r"v\d+\.\d+", version) and phone_id.isdigit() and token)


def send_template(event):
    if not event.order.whatsapp_opt_in:
        raise ProviderUnavailable("This customer has not opted in to WhatsApp updates.")
    version = os.getenv("WHATSAPP_GRAPH_VERSION", "").strip()
    phone_id = os.getenv("WHATSAPP_PHONE_NUMBER_ID", "").strip()
    token = os.getenv("WHATSAPP_ACCESS_TOKEN", "").strip()
    template = os.getenv(f"WHATSAPP_TEMPLATE_{event.event_type.upper()}", "").strip()
    language = os.getenv("WHATSAPP_TEMPLATE_LANGUAGE", "en_US").strip()
    if not re.fullmatch(r"v\d+\.\d+", version) or not phone_id.isdigit() or not token or not re.fullmatch(r"[a-z0-9_]+", template):
        raise ProviderUnavailable("Meta WhatsApp version, phone ID, token or approved event template is not configured.")
    payload = {
        "messaging_product": "whatsapp", "to": f"91{event.order.mobile}", "type": "template",
        "template": {"name": template, "language": {"code": language},
                     "components": [{"type": "body", "parameters": [{"type": "text", "text": event.order.number}]}]},
    }
    request = Request(
        f"https://graph.facebook.com/{version}/{phone_id}/messages",
        data=json.dumps(payload).encode(), method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    try:
        with urlopen(request, timeout=12) as response:
            data = json.load(response)
    except (HTTPError, URLError, ValueError, TimeoutError) as exc:
        raise ProviderUnavailable("Meta did not confirm WhatsApp message submission. Review the account before retrying.") from exc
    message_id = (data.get("messages") or [{}])[0].get("id") if isinstance(data, dict) else None
    if not message_id:
        raise ProviderUnavailable("Meta returned no WhatsApp message ID. Review before retrying.")
    return message_id
