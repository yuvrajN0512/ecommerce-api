import time

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from store.models import NotificationEvent
from store.whatsapp import send_template, whatsapp_configured


class Command(BaseCommand):
    help = "Submit queued WhatsApp templates to Meta. Requires --send. Add --watch to keep draining the queue."

    def add_arguments(self, parser):
        parser.add_argument("--send", action="store_true", help="Actually submit pending messages")
        parser.add_argument("--limit", type=int, default=20)
        parser.add_argument("--watch", action="store_true", help="Keep running, draining the queue on an interval")
        parser.add_argument("--interval", type=int, default=60, help="Seconds between passes in --watch mode")
        parser.add_argument("--requeue", action="store_true",
                            help="Move events parked in review back to pending, e.g. after fixing credentials")

    def handle(self, *args, **options):
        limit = options["limit"]
        if not 1 <= limit <= 100:
            raise ValueError("Limit must be from 1 to 100.")
        if options["requeue"]:
            moved = NotificationEvent.objects.filter(status="review", channel="whatsapp").update(status="pending", error="", updated_at=timezone.now())
            self.stdout.write(f"Requeued {moved} event(s) for another attempt.")
        if options["watch"]:
            interval = options["interval"]
            if not 5 <= interval <= 3600:
                raise ValueError("Interval must be from 5 to 3600 seconds.")
            if not options["send"]:
                raise ValueError("--watch needs --send; it exists to deliver messages.")
            self.stdout.write(f"Watching the WhatsApp queue every {interval}s. Ctrl+C to stop.")
            while True:
                try:
                    self._pass(limit, send=True)
                except KeyboardInterrupt:
                    raise
                except Exception as exc:  # a bad pass must not kill the worker
                    self.stderr.write(f"Pass failed, retrying next interval: {exc}")
                time.sleep(interval)
        self._pass(limit, send=options["send"])

    def _pass(self, limit, send):
        ids = list(NotificationEvent.objects.filter(status="pending", channel="whatsapp", order__whatsapp_opt_in=True).order_by("created_at").values_list("id", flat=True)[:limit])
        if send and not whatsapp_configured():
            # Sending now would park every queued message in review with no retry,
            # so the queue is left intact until Meta credentials are in place.
            self.stdout.write(f"WhatsApp is not configured yet; {len(ids)} event(s) left queued.")
            return
        if not send:
            self.stdout.write(f"{len(ids)} pending WhatsApp event(s). Use --send only after templates and credentials are configured.")
            return
        for event_id in ids:
            with transaction.atomic():
                event = NotificationEvent.objects.select_for_update().select_related("order").get(pk=event_id)
                if event.status != "pending":
                    continue
                event.status = "processing"
                event.save(update_fields=["status", "updated_at"])
            try:
                message_id = send_template(event)
            except Exception as exc:
                event.status = "review"
                event.error = str(exc)[:500]
                event.save(update_fields=["status", "error", "updated_at"])
                self.stderr.write(f"Event {event_id} needs review; no automatic retry.")
                continue
            event.status = "submitted"
            event.provider_reference = message_id
            event.error = ""
            event.save(update_fields=["status", "provider_reference", "error", "updated_at"])
            self.stdout.write(f"Submitted event {event_id} to Meta.")
