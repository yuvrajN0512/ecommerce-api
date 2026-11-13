"""Pricing and stock operations shared by the API and admin."""

import hashlib
import json
import os
from datetime import timedelta

from django.db import transaction
from django.db.models import F
from django.utils import timezone
from rest_framework.exceptions import APIException, ValidationError

from .integrations import create_razorpay_order
from .models import (Coupon, NotificationEvent, Order, OrderItem, Product, StockMovement,
                     StoreLocation, StoreSettings, Variant)
from .calendar import as_iso
from .shipping import delivery_modes, price_for_mode, quote_shipping


class Conflict(APIException):
    status_code = 409
    default_detail = "The request conflicts with the current store state."


def queue_notification(order, event_type):
    """Queue one event per channel the order can actually be reached on.

    The two are independent: a customer who declined WhatsApp still gets the
    email, and an order with no address on it still gets the WhatsApp message.
    The unique constraint on (order, event_type, channel) makes re-queuing safe.
    """
    if order.whatsapp_opt_in:
        NotificationEvent.objects.get_or_create(order=order, event_type=event_type, channel="whatsapp")
    if order.email:
        NotificationEvent.objects.get_or_create(order=order, event_type=event_type, channel="email")


def _lines(data, lock=False):
    requested = {}
    for item in data["items"]:
        key = (item["productId"], item["option"])
        requested[key] = requested.get(key, 0) + item["quantity"]
        if requested[key] > 10:
            raise ValidationError({"items": "Maximum 10 units per product and option."})
    # Fetch the optional category separately: PostgreSQL cannot FOR UPDATE
    # the nullable side of an outer join. Variant/product locks still protect
    # stock and product state while the order is created.
    queryset = Variant.objects.select_related("product").prefetch_related("product__category_ref").filter(
        product__slug__in={slug for slug, _ in requested},
        product__status=Product.Status.ACTIVE,
        is_active=True,
    ).order_by("id")
    if lock:
        queryset = queryset.select_for_update()
    # Evaluated once: re-iterating a select_for_update() queryset would lock again.
    variants = list(queryset)
    # The SKU is the authoritative key: PublicProductSerializer publishes it as the
    # option id, and it identifies exactly one row.
    found = {(v.product.slug, v.sku): v for v in variants}
    # An option_one alias keeps older bags working, but only where it still names
    # one variant. A product carrying a size and a colour has several variants
    # sharing an option_one ("1kg" in three colours), and resolving that to
    # whichever row happened to be last would sell the wrong one.
    by_option_one = {}
    for v in variants:
        by_option_one.setdefault((v.product.slug, v.option_one), []).append(v)
    for key, rows in by_option_one.items():
        if len(rows) == 1:
            found.setdefault(key, rows[0])
    lines = []
    for key, quantity in sorted(requested.items()):
        variant = found.get(key)
        if variant is None:
            raise ValidationError({"items": f"{key[0]} ({key[1]}) is unavailable."})
        # Available, not on hand: units already committed to an unshipped order
        # are still physically here but are spoken for, and damaged stock is
        # counted on hand too. Selling against either would oversell.
        # A reserved product is ordered ahead of the stock rather than out of
        # it, so the oversell guard does not apply: the storefront shows it as
        # available and refusing here would reject the order Reserve exists to
        # take. `Variant.available` floors at zero, so the extra commitment
        # shows up as committed units and never as a negative count.
        if not variant.product.is_reserve and (sellable := variant.available) < quantity:
            raise Conflict(f"Only {sellable} units remain for {variant.sku}.")
        lines.append((variant, quantity))
    return lines



def _estimate_date(priced, key):
    """One date out of the quote, or None when no rule promised one."""
    estimate = priced.get("delivery_estimate")
    return estimate.get(key) if estimate else None


def _location_name(location_id):
    if not location_id:
        return ""
    location = StoreLocation.objects.filter(pk=location_id).first()
    return location.name[:160] if location else ""


def quote(data, lock=False):
    lines = _lines(data, lock=lock)
    manual_required = any(v.product.is_preorder for v, _ in lines)
    subtotal = sum(v.price_paise * quantity for v, quantity in lines)
    settings = StoreSettings.current()
    state = data.get("state", "")
    # One place decides delivery, for the admin and for checkout alike, so a
    # configured price and a quoted price cannot drift. `fee_paise` is None when
    # no rate covers this cart, which is a refusal to deliver rather than a free
    # one -- place_order below turns it into a plain error.
    # The basket may be posted, driven round by the shop, or collected, and the
    # customer says which. An unrecognised mode is treated as posting rather
    # than refused, so an older page that knows nothing of the other two still
    # checks out exactly as it did.
    mode = data.get("delivery_mode") or "ship"
    location_id = data.get("pickup_location") or data.get("delivery_location")
    chosen = price_for_mode(mode, lines, state, data.get("pincode", ""), subtotal,
                            location_id=int(location_id) if str(location_id or "").isdigit() else None)
    deliverable = chosen is not None
    # Everything on offer, so the page can show the choice rather than guess it.
    offered = delivery_modes(lines, state, data.get("pincode", ""), subtotal)
    # A refusal still has to answer every key a caller reads, so it borrows the
    # shape of the posted answer rather than inventing a shorter one.
    delivery = chosen or {**offered["ship"], "mode": mode, "location_id": None}
    shipping = delivery["fee_paise"] or 0
    discount = 0
    coupon_code = data.get("coupon_code", "").strip().upper()
    if coupon_code:
        queryset = Coupon.objects.filter(code__iexact=coupon_code, is_active=True)
        if lock:
            queryset = queryset.select_for_update()
        coupon = queryset.first()
        if not coupon or (coupon.starts_at and coupon.starts_at > timezone.now()) or (coupon.expires_at and coupon.expires_at <= timezone.now()) or (coupon.usage_limit is not None and coupon.times_used >= coupon.usage_limit):
            raise ValidationError({"coupon_code": "This coupon is unavailable or expired."})
        if subtotal < coupon.minimum_order_paise:
            raise ValidationError({"coupon_code": "This order does not meet the coupon minimum."})
        product_ids = set(coupon.products.values_list("id", flat=True))
        category_ids = set(coupon.categories.values_list("id", flat=True))
        eligible = sum(v.price_paise * quantity for v, quantity in lines if (not product_ids and not category_ids) or v.product_id in product_ids or v.product.category_ref_id in category_ids)
        if not eligible:
            raise ValidationError({"coupon_code": "This coupon does not apply to these products."})
        if coupon.kind == Coupon.Kind.PERCENT:
            discount = eligible * coupon.value // 100
        elif coupon.kind == Coupon.Kind.FIXED:
            discount = min(eligible, coupon.value)
        else:
            shipping = 0
    has_reserve = any(variant.product.is_reserve for variant, _ in lines)
    pay_by_hand = manual_required or has_reserve
    return {
        "items": [
            {"productId": v.product.slug, "sku": v.sku, "name": v.product.name,
             "option_one": v.option_one, "option_two": v.option_two, "quantity": quantity,
             "unit_price_paise": v.price_paise, "line_total_paise": v.price_paise * quantity}
            for v, quantity in lines
        ],
        "subtotal_paise": subtotal,
        "discount_paise": discount,
        "coupon_code": coupon_code,
        "shipping_paise": shipping,
        "total_paise": subtotal - discount + shipping,
        # What the shopper may choose between, and whether we deliver here at all.
        "deliverable": deliverable,
        "shipping_options": delivery["options"],
        "shipping_zone": delivery["zone"],
        # The profiles this basket splits across, so the admin and the shopper
        # can both see why a cart is carrying two charges.
        "groups": delivery["groups"],
        # One entry per parcel: what carries it, from which zone, for how much
        # and how long. This is what the checkout shows and what the order
        # keeps a copy of.
        "shipping_parcels": delivery["parcels"],
        "shipping_method": delivery["method"],
        "estimated_min_days": delivery["min_delivery_days"],
        "estimated_max_days": delivery["max_delivery_days"],
        "delivery_mode": delivery["mode"],
        # Real dates, against the shop's working days, cutoff and holidays.
        # None when no rule covers this order, which the page reads as "we have
        # not promised a date" rather than inventing one.
        "delivery_estimate": as_iso(delivery.get("estimate")),
        "delivery_location_id": delivery.get("location_id"),
        # Posting, the shop's own rounds and collection, each standing alone.
        "delivery_options": offered,
        # A preorder and a reserved product are both paid by arrangement with
        # the team rather than over the counter, so either one withdraws online
        # payment for the whole cart and offers manual even where the shop has
        # pay-later switched off -- otherwise neither could be bought. They are
        # reported separately because the checkout words them differently, and
        # because only Reserve also sells ahead of the stock.
        "manual_required": manual_required,
        "manual_available": pay_by_hand or settings.manual_payment_enabled,
        "online_available": (not pay_by_hand) and bool(os.getenv("RAZORPAY_KEY_ID") and os.getenv("RAZORPAY_KEY_SECRET")),
        "reserve_required": has_reserve,
    }, lines


@transaction.atomic
def place_order(data, idempotency_key, customer=None):
    fingerprint = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    previous = Order.objects.filter(idempotency_key=idempotency_key).first()
    if previous:
        if previous.request_hash != fingerprint:
            raise Conflict("This idempotency key was used for a different order.")
        if previous.status == Order.Status.CANCELLED:
            raise Conflict("This payment attempt has expired. Start a new checkout.")
        return previous, False
    settings = StoreSettings.current()
    if not settings.checkout_enabled or not settings.tax_policy_confirmed:
        raise Conflict("Checkout has not been enabled by the store owner.")
    is_manual = data["payment_method"] == Order.PaymentMethod.MANUAL
    is_online = not is_manual
    # Read straight off the requested products rather than from the priced
    # quote: a cart that cannot be priced at all -- a line that has since sold
    # out -- must still fail on the payment method first, as it always did.
    # Preorder and Reserve both mean the money is collected by hand, so either
    # one refuses an online attempt and permits a manual one.
    requested_slugs = {item["productId"] for item in data["items"]}
    has_reserve = Product.objects.filter(slug__in=requested_slugs, is_reserve=True).exists()
    has_preorder = Product.objects.filter(slug__in=requested_slugs, is_preorder=True).exists()
    if is_manual and not (settings.manual_payment_enabled or has_reserve or has_preorder):
        raise ValidationError({"payment_method": "Pay later is currently unavailable."})
    if is_online and has_preorder:
        raise ValidationError({"payment_method": "Preorders are paid later. We will contact you soon."})
    if is_online and has_reserve:
        raise ValidationError({"payment_method": "This order holds a reserved product, which is paid once our team contacts you. Choose Pay later."})
    priced, lines = quote(data, lock=True)
    # No rate covers this cart, so the shop has not set a price for delivering
    # it. Refused here rather than written at zero, which would ship it free.
    if not priced["deliverable"]:
        if (data.get("delivery_mode") or "ship") != "ship":
            raise ValidationError({"delivery_mode": "That delivery option is no longer available. "
                                                    "Choose another before placing the order."})
        raise ValidationError({"pincode": "We cannot deliver this order to that address yet. "
                                          "Please contact us and we will arrange it."})
    order = Order.objects.create(
        idempotency_key=idempotency_key, request_hash=fingerprint,
        customer=customer,
        # Copied, not read through the relation: a later change of Google address
        # must not rewrite where an old receipt was sent.
        email=customer.email if customer else "",
        guest_name=data["name"], mobile=data["phone"], street_address=data["address"],
        whatsapp_opt_in=data.get("whatsapp_opt_in", False),
        whatsapp_opt_in_at=timezone.now() if data.get("whatsapp_opt_in") else None,
        city=data["city"], state=data["state"], pincode=data["pincode"],
        payment_method=data["payment_method"], payment_status=Order.PaymentStatus.PENDING,
        # Only a Razorpay attempt expires. A pay-later order waits for the team
        # to collect, and they close it by hand if the customer never pays.
        payment_expires_at=timezone.now() + timedelta(minutes=30) if is_online else None,
        subtotal_paise=priced["subtotal_paise"], discount_paise=priced["discount_paise"],
        coupon_code=priced["coupon_code"], shipping_paise=priced["shipping_paise"],
        total_paise=priced["total_paise"],
        # Copied as text from the quote just taken under lock, so the order
        # keeps what it was actually charged and promised even after the rate
        # behind it is renamed, repriced or deleted.
        shipping_method=priced["shipping_method"][:160],
        shipping_zone_name=priced["shipping_zone"][:160],
        delivery_mode=priced["delivery_mode"],
        pickup_location_id=priced["delivery_location_id"],
        # Copied as text for the same reason as the courier method above: a
        # counter that closes must not blank out where an old order said to go.
        pickup_location_name=_location_name(priced["delivery_location_id"]),
        estimated_min_days=priced["estimated_min_days"],
        estimated_max_days=priced["estimated_max_days"],
        estimated_dispatch_date=_estimate_date(priced, "dispatch_date"),
        estimated_delivery_date=_estimate_date(priced, "latest_date"),
    )
    if priced["coupon_code"]:
        Coupon.objects.filter(code__iexact=priced["coupon_code"]).update(times_used=F("times_used") + 1)
    for variant, quantity in lines:
        OrderItem.objects.create(
            order=order, variant=variant, sku=variant.sku, name=variant.product.name,
            option_one=variant.option_one, option_two=variant.option_two, unit_price_paise=variant.price_paise,
            quantity=quantity, line_total_paise=variant.price_paise * quantity,
        )
        # Placing an order commits the units; it does not remove them from the
        # warehouse. `Variant.committed` reads that straight off the OrderItem
        # above, so there is nothing to write here and no movement to record --
        # on hand only changes when the parcel actually ships.
    if is_online:
        order.razorpay_order_id = create_razorpay_order(order)
        order.save(update_fields=["razorpay_order_id", "updated_at"])
    if customer and customer.mobile != data["phone"]:
        customer.mobile = data["phone"]
        customer.save(update_fields=["mobile"])
    if not is_online:
        queue_notification(order, "order_placed")
    return order, True


@transaction.atomic
def mark_order_paid(razorpay_order_id, payment):
    order = Order.objects.select_for_update().get(razorpay_order_id=razorpay_order_id)
    if (payment.get("order_id") != razorpay_order_id or payment.get("status") != "captured"
            or payment.get("currency") != "INR" or payment.get("amount") != order.total_paise):
        raise ValidationError({"payment": "Captured payment details do not match this order."})
    if order.status == Order.Status.CANCELLED:
        raise Conflict("This order was cancelled. Review payment for a refund.")
    if order.payment_status == Order.PaymentStatus.PAID:
        if order.razorpay_payment_id != payment.get("id"):
            raise Conflict("A different payment is already recorded for this order.")
        return order
    order.payment_status = Order.PaymentStatus.PAID
    order.razorpay_payment_id = payment["id"]
    order.paid_at = timezone.now()
    order.save(update_fields=["payment_status", "razorpay_payment_id", "paid_at", "updated_at"])
    queue_notification(order, "payment_received")
    queue_notification(order, "order_placed")
    return order


@transaction.atomic
def adjust_stock(variant_id, delta, reason, note, actor):
    """Move units between the inventory states, the way Shopify's adjustments do.

    `delta` is signed and its meaning depends on the reason, because the states
    it touches differ:

    * received / correction / return move units in or out of `on hand`
    * damage (negative) moves units from sellable into `unavailable` without
      changing `on hand` -- damaged goods are still on the shelf, just not for
      sale -- and release (positive) is its counterpart, putting them back

    Both of those subtract the delta from `unavailable`, which is why they share
    a branch: damage arrives negative and release positive.

    Committed is never written here. It belongs to the orders.
    """
    variant = Variant.objects.select_for_update().get(pk=variant_id)
    if reason in {StockMovement.Reason.DAMAGE, StockMovement.Reason.RELEASE}:
        unavailable = variant.unavailable - delta
        if unavailable < 0:
            raise Conflict("There are not that many units held as unavailable.")
        if unavailable > variant.stock_on_hand:
            raise Conflict("Cannot hold more units than are on hand.")
        # Writing off stock that is already promised to someone would leave an
        # order that cannot be filled, so the shortfall is refused here.
        if variant.stock_on_hand - unavailable < variant.committed:
            raise Conflict(f"{variant.committed} units are committed to unshipped orders and cannot be written off.")
        variant.unavailable = unavailable
        variant.save(update_fields=["unavailable"])
    else:
        on_hand = variant.stock_on_hand + delta
        if on_hand < 0:
            raise Conflict("Adjustment would make stock negative.")
        if on_hand < variant.unavailable:
            raise Conflict("Adjustment would leave fewer units on hand than are held as unavailable.")
        if on_hand - variant.unavailable < variant.committed:
            raise Conflict(f"{variant.committed} units are committed to unshipped orders and cannot be removed.")
        variant.stock_on_hand = on_hand
        # Receiving stock settles what was expected from the supplier.
        fields = ["stock_on_hand"]
        if reason == StockMovement.Reason.RECEIVED and delta > 0 and variant.incoming:
            variant.incoming = max(variant.incoming - delta, 0)
            fields.append("incoming")
        variant.save(update_fields=fields)
    StockMovement.objects.create(variant=variant, delta=delta, reason=reason, note=note, actor=actor)
    return variant


@transaction.atomic
def set_incoming(variant_id, units, note, actor):
    """Record what is expected from a supplier. Not stock, so it moves no state."""
    variant = Variant.objects.select_for_update().get(pk=variant_id)
    variant.incoming = max(int(units), 0)
    variant.save(update_fields=["incoming"])
    return variant


@transaction.atomic
def restock_return(return_request, actor=None):
    """Put a received return's units back on hand.

    Returns had never restocked anything: the RETURN reason existed on
    StockMovement but nothing wrote one, so returned goods silently left the
    inventory for good.

    Only units that actually left restock, and only once. The shipment is what
    took them off the shelf, so its movement is the evidence that there is
    anything to put back: without this an order marked delivered without ever
    shipping would invent stock, and a second call would invent it again.
    """
    order = return_request.order
    shipped = StockMovement.objects.filter(order=order, reason=StockMovement.Reason.ORDER).exists()
    already = StockMovement.objects.filter(order=order, reason=StockMovement.Reason.RETURN).exists()
    if not shipped or already:
        return
    for item in return_request.order.items.select_related("variant").order_by("variant_id"):
        variant = Variant.objects.select_for_update().get(pk=item.variant_id)
        variant.stock_on_hand += item.quantity
        variant.save(update_fields=["stock_on_hand"])
        StockMovement.objects.create(
            variant=variant, delta=item.quantity, reason=StockMovement.Reason.RETURN,
            order=return_request.order, actor=actor, note=f"Return {return_request.order.number} received",
        )


# An order may be put on hold from any stage before dispatch, and resumes to the
# stage it would have been at. Shipping is only reachable once it is packed again.
ORDER_TRANSITIONS = {
    Order.Status.PLACED: {Order.Status.CONFIRMED, Order.Status.PACKED, Order.Status.ON_HOLD, Order.Status.CANCELLED},
    Order.Status.CONFIRMED: {Order.Status.PROCESSING, Order.Status.ON_HOLD, Order.Status.CANCELLED},
    Order.Status.PROCESSING: {Order.Status.PACKED, Order.Status.ON_HOLD, Order.Status.CANCELLED},
    Order.Status.ON_HOLD: {Order.Status.CONFIRMED, Order.Status.PROCESSING, Order.Status.PACKED, Order.Status.CANCELLED},
    Order.Status.PACKED: {Order.Status.SHIPPED, Order.Status.ON_HOLD, Order.Status.CANCELLED},
    Order.Status.SHIPPED: {Order.Status.DELIVERED, Order.Status.RETURNED},
    Order.Status.DELIVERED: {Order.Status.RETURNED},
}


def status_route(current, target):
    """Shortest run of allowed steps from `current` to `target`, or [] if there is none.

    Staff pick an outcome ("in progress"), not each intermediate step, so a bulk
    action walks the order through the stages between. Every step still goes
    through change_order_status, so none of its rules are bypassed.
    """
    if current == target:
        return []
    queue, seen = [(current, [])], {current}
    while queue:
        node, path = queue.pop(0)
        for nxt in sorted(ORDER_TRANSITIONS.get(node, set())):
            if nxt in seen:
                continue
            route = path + [nxt]
            if nxt == target:
                return route
            seen.add(nxt)
            queue.append((nxt, route))
    return []


@transaction.atomic
def change_order_status(order_id, status, tracking_number=None, staff_note=None):
    order = Order.objects.select_for_update().get(pk=order_id)
    # Nothing leaves the warehouse unpaid. Cash on delivery used to be the one
    # exception — its "COD due" status sat outside this set on purpose — and
    # folding it into manual payment retired that exception with it: staff
    # record the bank, UPI or cash reference, and only then does the order move.
    if order.payment_status in {Order.PaymentStatus.PENDING, Order.PaymentStatus.FAILED} and status != Order.Status.CANCELLED:
        raise Conflict("Payment must be captured before fulfilment.")
    if status not in ORDER_TRANSITIONS.get(order.status, set()):
        raise Conflict(f"Cannot change {order.status} to {status}.")
    if status == Order.Status.CANCELLED and not (
        order.payment_method == Order.PaymentMethod.MANUAL and order.payment_status != Order.PaymentStatus.PAID
    ):
        raise Conflict("Paid orders require payment and refund reconciliation before cancellation. Contact support for manual review.")
    if status == Order.Status.SHIPPED and not (tracking_number or order.tracking_number):
        raise ValidationError({"tracking_number": "A tracking number is required before shipping."})
    # Cancelling no longer restocks: an unshipped order never took the units out
    # of the warehouse, it only held them as committed, and leaving CANCELLED out
    # of UNFULFILLED_STATUSES releases that on its own. An order cannot reach
    # CANCELLED from SHIPPED, so there is no case here where stock did leave.
    if status == Order.Status.SHIPPED:
        for item in order.items.select_related("variant").order_by("variant_id"):
            variant = Variant.objects.select_for_update().get(pk=item.variant_id)
            if variant.stock_on_hand < item.quantity:
                raise Conflict(f"Only {variant.stock_on_hand} units are on hand for {variant.sku}.")
            variant.stock_on_hand -= item.quantity
            variant.save(update_fields=["stock_on_hand"])
            StockMovement.objects.create(variant=variant, delta=-item.quantity, reason=StockMovement.Reason.ORDER, order=order)
    order.status = status
    if tracking_number is not None:
        order.tracking_number = tracking_number
    if staff_note is not None:
        order.staff_note = staff_note
    order.save()
    if status in {Order.Status.CANCELLED, Order.Status.SHIPPED, Order.Status.DELIVERED}:
        queue_notification(order, f"order_{status}")
    return order


@transaction.atomic
def release_unpaid_order(order_id):
    """Close an old, provider-verified, never-attempted checkout."""
    order = Order.objects.select_for_update().get(pk=order_id)
    if (order.payment_method == Order.PaymentMethod.MANUAL or order.payment_status != Order.PaymentStatus.PENDING
            or order.status != Order.Status.PLACED or not order.payment_expires_at
            or order.payment_expires_at > timezone.now() - timedelta(days=7)):
        raise Conflict("Only old, unpaid online orders can be closed.")
    # Nothing to restock: the order never shipped, so its units were only ever
    # committed, and cancelling it releases them by itself.
    order.status = Order.Status.CANCELLED
    order.payment_status = Order.PaymentStatus.FAILED
    order.staff_note = "Unpaid online checkout closed after provider review. A late capture requires refund review."
    order.save(update_fields=["status", "payment_status", "staff_note", "updated_at"])
    queue_notification(order, "order_cancelled")
    return order
