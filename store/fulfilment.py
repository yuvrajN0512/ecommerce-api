"""Parcels: creating them, moving them, and what the order does in response.

Fulfilment is kept apart from `Order.status` on purpose. That field defines
which orders hold committed stock (`Order.UNFULFILLED_STATUSES`), so putting
eight courier states into it would let a tracking update move every inventory
figure in the shop. A shipment moves on its own here, and the order follows at
only the two points the warehouse actually cares about: the parcel leaving, and
the parcel arriving.

Nothing in this module is customer-facing. The owner does not want shoppers
tracking orders, so these records exist for staff fulfilment alone.
"""

from django.db import transaction
from django.utils import timezone

from .models import Order, Shipment, ShipmentItem, ShipmentTrackingEvent
from .services import Conflict, change_order_status, queue_notification


class FulfilmentError(Conflict):
    """Something about this parcel does not add up. Reported, not guessed at."""


def remaining_to_ship(order):
    """How many of each line are not yet in a parcel, keyed by order item id.

    Counted against shipments that still stand: a parcel returned to origin has
    given its contents back, so those units are available to send again rather
    than written off as already gone.
    """
    counted = {}
    for shipment in order.shipments.exclude(status=Shipment.Status.RETURNED).prefetch_related("items"):
        for item in shipment.items.all():
            counted[item.order_item_id] = counted.get(item.order_item_id, 0) + item.quantity
    return {line.id: line.quantity - counted.get(line.id, 0) for line in order.items.all()}


@transaction.atomic
def create_shipment(order, *, lines=None, carrier=None, package=None, method="",
                    tracking_number="", tracking_url="", notes="", user=None):
    """Put some of an order in a box.

    `lines` maps order item id to quantity. Left out, the whole of what has not
    yet been sent goes in one parcel, which is what a single-parcel order means
    and saves the common case from listing itself.
    """
    order = Order.objects.select_for_update().get(pk=order.pk)
    outstanding = remaining_to_ship(order)
    if lines is None:
        lines = {item_id: quantity for item_id, quantity in outstanding.items() if quantity > 0}
    if not lines:
        raise FulfilmentError("Every line on this order is already in a parcel.")

    cleaned = {}
    for item_id, quantity in lines.items():
        quantity = int(quantity)
        if quantity <= 0:
            continue
        if item_id not in outstanding:
            raise FulfilmentError("That line is not on this order.")
        if quantity > outstanding[item_id]:
            raise FulfilmentError(
                f"Only {outstanding[item_id]} of that line are left to send."
            )
        cleaned[item_id] = quantity
    if not cleaned:
        raise FulfilmentError("Choose at least one item to put in the parcel.")

    shipment = Shipment.objects.create(
        order=order,
        carrier=carrier,
        # Copied now, so removing the courier record later cannot blank it.
        carrier_name=carrier.name if carrier else "",
        package=package,
        method=method or order.shipping_method,
        tracking_number=str(tracking_number or "").strip(),
        tracking_url=str(tracking_url or "").strip(),
        estimated_delivery_date=order.estimated_delivery_date,
        notes=notes,
    )
    for item_id, quantity in cleaned.items():
        ShipmentItem.objects.create(shipment=shipment, order_item_id=item_id, quantity=quantity)
    record_event(shipment, Shipment.Status.PENDING, note="Parcel created", user=user,
                 move_order=False)
    return shipment


@transaction.atomic
def record_event(shipment, status, *, note="", location="", occurred_at=None, user=None,
                 move_order=True):
    """Write what happened to a parcel, and let the order follow if it should.

    The event is always written, even when the status is unchanged: "still in
    transit, held at depot" is worth keeping. The shipment's own status moves
    only forwards out of a settled state, which `Shipment.may_become` decides.
    """
    shipment = Shipment.objects.select_for_update().get(pk=shipment.pk)
    if not shipment.may_become(status):
        raise FulfilmentError(
            f"This parcel is already {shipment.get_status_display().lower()}, "
            "so it cannot be moved again. Create a new parcel instead."
        )

    now = occurred_at or timezone.now()
    ShipmentTrackingEvent.objects.create(
        shipment=shipment, status=status, note=note, location=location,
        occurred_at=now, recorded_by=user,
    )

    changed = ["status", "updated_at"]
    shipment.status = status
    if status in Shipment.IN_FLIGHT and shipment.dispatched_at is None:
        shipment.dispatched_at = now
        changed.append("dispatched_at")
    if status == Shipment.Status.DELIVERED:
        shipment.delivered_at = now
        changed.append("delivered_at")
    shipment.save(update_fields=changed)

    if move_order:
        _follow(shipment, status)
    return shipment


def set_tracking(shipment, tracking_number, tracking_url="", user=None):
    """Record a tracking number, and tell the customer the first time there is one.

    Only on the first one. A number corrected after a typo is the shop fixing
    its own records, not news, and a second message would read as a second
    parcel that does not exist.
    """
    number = str(tracking_number or "").strip()
    first_time = bool(number) and not shipment.tracking_number
    shipment.tracking_number = number
    if tracking_url:
        shipment.tracking_url = str(tracking_url).strip()
    shipment.save(update_fields=["tracking_number", "tracking_url", "updated_at"])
    if first_time:
        order = shipment.order
        if not order.tracking_number:
            order.tracking_number = number
            order.save(update_fields=["tracking_number", "updated_at"])
        queue_notification(order, "tracking_assigned")
        # The order may have been waiting on exactly this. A parcel already out
        # with no number held it back above; now there is one, it can catch up.
        if shipment.status in Shipment.IN_FLIGHT:
            order.refresh_from_db()
            _follow(shipment, shipment.status)
    return shipment


def _follow(shipment, status):
    """Tell the customer, and move the order if this is one of its two moments.

    The two are kept apart deliberately. "Out for delivery" is both a thing
    worth saying and a state inside `IN_FLIGHT`, so deciding them in one chain
    meant whichever branch came first swallowed the other.
    """
    order = shipment.order

    # ---- what the customer is told ----
    if status == Shipment.Status.OUT_FOR_DELIVERY:
        queue_notification(order, "order_out_for_delivery")
    elif status == Shipment.Status.FAILED:
        # The order itself moves nowhere: a failed delivery is usually
        # re-attempted, and changing it would take the order out of the
        # fulfilment queue exactly when somebody needs to look at it. The
        # customer is told, because they are the one who waited in for it.
        queue_notification(order, "order_delivery_failed")

    # ---- whether the order moves ----
    if status in Shipment.IN_FLIGHT and order.status in {
        Order.Status.CONFIRMED, Order.Status.PROCESSING, Order.Status.PACKED,
    }:
        # Only once every line is on its way. A half-sent order is still being
        # packed, and saying otherwise would release stock that has not left.
        if not all(left <= 0 for left in remaining_to_ship(order).values()):
            return
        # A box can physically go out before anyone types its number in, but an
        # order is not shipped without one -- that rule predates this module and
        # the warehouse relies on it. So the parcel moves and the order waits;
        # `set_tracking` brings it up to date when the number arrives.
        if not (shipment.tracking_number or order.tracking_number):
            return
        change_order_status(order.pk, Order.Status.SHIPPED,
                            tracking_number=shipment.tracking_number)
        return

    if status == Shipment.Status.DELIVERED and order.status == Order.Status.SHIPPED:
        if all(parcel.status == Shipment.Status.DELIVERED
               for parcel in order.shipments.exclude(status=Shipment.Status.RETURNED)):
            change_order_status(order.pk, Order.Status.DELIVERED)
