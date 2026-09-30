"""Drain the email channel of the notification queue through Brevo.

The counterpart to send_whatsapp, and deliberately the same shape: the two
channels share one outbox, and each worker only ever touches its own rows. Like
that one, it reports what is queued and refuses to send until Brevo is
configured, so a half-finished setup parks nothing in review.
"""

import time

from django.core.management.base import BaseCommand
from django.db import transaction

from store.integrations import brevo_configured, send_order_email
from store.models import NotificationEvent


class Command(BaseCommand):
    help = "Send queued order notification emails through Brevo."

    def add_arguments(self, parser):
        parser.add_argument("--send", action="store_true", help="Actually submit pending emails")
        parser.add_argument("--limit", type=int, default=50, help="How many to take in one pass")
        parser.add_argument("--interval", type=int, default=0,
                            help="Seconds between passes; 0 runs a single pass and exits")
        parser.add_argument("--retry-review", action="store_true",
                            help="Move events parked in review back to pending, e.g. after fixing credentials")

    def handle(self, *args, **options):
        if options["retry_review"]:
            moved = NotificationEvent.objects.filter(status="review", channel="email").update(status="pending", error="")
            self.stdout.write(f"Moved {moved} email event(s) back to pending.")

        interval = options["interval"]
        limit = options["limit"]
        if interval:
            while True:
                try:
                    self._pass(limit, send=options["send"])
                except KeyboardInterrupt:
                    raise
                except Exception as exc:  # a bad pass must not kill the worker
                    self.stderr.write(f"Pass failed, retrying next interval: {exc}")
                time.sleep(interval)
        self._pass(limit, send=options["send"])

    def _pass(self, limit, send):
        ids = list(NotificationEvent.objects.filter(status="pending", channel="email")
                   .exclude(order__email="")
                   .order_by("created_at").values_list("id", flat=True)[:limit])
        if send and not brevo_configured():
            # Sending now would park every queued email in review with no retry,
            # so the queue is left intact until the Brevo key is in place.
            self.stdout.write(f"Brevo is not configured yet; {len(ids)} event(s) left queued.")
            return
        if not send:
            self.stdout.write(f"{len(ids)} pending email event(s). Use --send once BREVO_API_KEY is set.")
            return
        for event_id in ids:
            with transaction.atomic():
                event = NotificationEvent.objects.select_for_update().select_related("order").get(pk=event_id)
                if event.status != "pending":
                    continue
                event.status = "processing"
                event.save(update_fields=["status", "updated_at"])
            try:
                message_id = send_order_email(event.order, event.event_type)
            except Exception as exc:
                event.status = "review"
                event.error = str(exc)[:500]
                event.save(update_fields=["status", "error", "updated_at"])
                self.stderr.write(f"Event {event_id} needs review; no automatic retry.")
                continue
            event.status = "submitted"
            event.provider_reference = str(message_id)[:120]
            event.error = ""
            event.save(update_fields=["status", "provider_reference", "error", "updated_at"])
            self.stdout.write(f"Submitted event {event_id} to Brevo.")
