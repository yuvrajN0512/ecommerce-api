"""Tell customers whose parcels have passed the date they were promised.

The only fulfilment message nothing can raise by itself. Every other one
follows something that happened -- a parcel left, a courier tried the door. A
delay is the absence of an event, so somebody has to come looking for it, which
is what this command does on a schedule.

Run it once a day:

    python manage.py flag_late_deliveries          # report only
    python manage.py flag_late_deliveries --queue  # and raise the messages

Reporting by default and queueing only when asked, because the first thing a
new shop wants to know is how many it would message, not to discover afterwards
that it told four hundred people their order was late.
"""

from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from ...models import Order, Shipment
from ...services import queue_notification


class Command(BaseCommand):
    help = "Find parcels past their promised delivery date and optionally tell the customer."

    def add_arguments(self, parser):
        parser.add_argument("--queue", action="store_true",
                            help="Raise the delay message, rather than only reporting it.")
        parser.add_argument("--grace-days", type=int, default=1,
                            help="Days past the promise before a parcel counts as late (default 1).")

    def handle(self, *args, **options):
        grace = max(0, options["grace_days"])
        cutoff = timezone.localdate() - timedelta(days=grace)

        # Still genuinely out: a delivered, failed or returned parcel has had
        # its own message and is not late, it is finished.
        late = (Shipment.objects
                .filter(status__in=Shipment.IN_FLIGHT,
                        estimated_delivery_date__isnull=False,
                        estimated_delivery_date__lt=cutoff)
                .select_related("order")
                .order_by("estimated_delivery_date"))

        seen, queued = set(), 0
        for parcel in late:
            order = parcel.order
            # Cancelled and refunded orders are nobody's delivery any more.
            if order.status in {Order.Status.CANCELLED, Order.Status.REFUNDED}:
                continue
            if order.id in seen:
                continue
            seen.add(order.id)
            overdue = (timezone.localdate() - parcel.estimated_delivery_date).days
            self.stdout.write(
                f"{order.number}  {parcel.number}  promised "
                f"{parcel.estimated_delivery_date}  {overdue} day(s) late"
            )
            if options["queue"]:
                # The outbox's unique constraint keeps this to one message per
                # order however many times the command runs.
                queue_notification(order, "order_delayed")
                queued += 1

        if not seen:
            self.stdout.write(self.style.SUCCESS("Nothing is past its promised date."))
            return
        if options["queue"]:
            self.stdout.write(self.style.SUCCESS(
                f"{len(seen)} late order(s); {queued} delay message(s) raised."))
        else:
            self.stdout.write(self.style.WARNING(
                f"{len(seen)} late order(s). Re-run with --queue to tell them."))
