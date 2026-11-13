"""What delivery costs, decided in one place.

Checkout and the admin both come here, so a price quoted to a shopper and a
price the owner sees configured cannot drift apart. Nothing in this module
reads anything the browser sent except the address: the cart is priced from
the database rows behind it, so a posted shipping charge is never trusted.

The shape of an answer:

    options  -- every rate the cart is eligible for, cheapest first
    fee      -- what is actually charged: the dearest eligible rate
    zone     -- the zone that claimed the address, or None

One parcel carries one rate, and that rate is the dearest the cart qualifies
for. A basket holding a heavy spool and a light shirt posts as one box, so the
spool's weight band decides the price and the shirt's flat rate does not
undercut it. Charging the cheapest would let a flat rate quietly cancel every
weight band above it, which is how a shop loses money on postage.

`fee` is None when nothing is eligible. That is a refusal to deliver, not free
delivery: a zone with no matching rate means the shop has not set a price for
this cart, and charging nothing would be a worse answer than saying so.
"""

from .calendar import estimate_for
from .models import (LocalDeliverySettings, PincodeServiceability, ShippingProfile,
                     ShippingRate, ShippingZone, StoreLocation)


def _grams_by_category(lines):
    """Parcel weight, split by the category each line is filed under.

    Keyed by `category_ref_id`, which is what a rate's `category` points at. A
    product with no category lands under None and is only ever weighed by an
    unscoped rate.
    """
    grams = {}
    total = 0
    for variant, quantity in lines:
        weight = (variant.weight_grams or 0) * quantity
        total += weight
        key = variant.product.category_ref_id
        grams[key] = grams.get(key, 0) + weight
    return grams, total


def _subtotal_by_category(lines):
    values = {}
    for variant, quantity in lines:
        key = variant.product.category_ref_id
        values[key] = values.get(key, 0) + variant.price_paise * quantity
    return values


def default_profile():
    return ShippingProfile.objects.filter(is_default=True, is_active=True).first()


def split_by_profile(lines):
    """Group the cart by the profile that governs each line.

    A product assigned to a profile goes there; everything else falls to the
    default. Assignments are read in one query rather than per line, because a
    basket of twenty would otherwise be twenty round trips.

    Returns a list of (profile, lines) so the order of groups is stable, and an
    `unassignable` flag for the case where a product has been moved to a profile
    that has since been switched off -- that is a refusal, not a fallback,
    because quietly reverting to the default would charge the wrong price.
    """
    product_ids = {variant.product_id for variant, _ in lines}
    assigned = {}
    if product_ids:
        owned = (ShippingProfile.objects
                 .filter(assignments__product_id__in=product_ids)
                 .values_list("assignments__product_id", "id", "is_active"))
        assigned = {product_id: (profile_id, active) for product_id, profile_id, active in owned}

    fallback = default_profile()
    groups, unassignable = {}, False
    for variant, quantity in lines:
        profile_id, active = assigned.get(variant.product_id, (None, True))
        if profile_id is None:
            if fallback is None:
                unassignable = True
                continue
            key = fallback.id
        elif not active:
            unassignable = True
            continue
        else:
            key = profile_id
        groups.setdefault(key, []).append((variant, quantity))

    by_id = {profile.id: profile for profile in ShippingProfile.objects.filter(id__in=groups)}
    ordered = [(by_id[key], groups[key]) for key in sorted(groups) if key in by_id]
    return ordered, unassignable


def zone_for(state, pincode="", profile=None):
    """The zone that claims this address, within one profile.

    A pincode listed on a zone wins over the state lists, which is the whole
    point of listing it. Zones are checked in a stable order so two shops with
    the same configuration always answer alike.
    """
    if profile is None:
        profile = ShippingProfile.objects.filter(is_default=True, is_active=True).first()
    if profile is None:
        return None
    zones = list(
        ShippingZone.objects.filter(profile=profile, is_active=True).order_by("name", "id")
    )
    code = str(pincode or "").strip()
    for zone in zones:
        if code and code in {str(value).strip() for value in (zone.pincodes or [])}:
            return zone
    for zone in zones:
        if zone.covers(state):
            return zone
    # Named nowhere, or named somewhere no zone wants. The fallback zone takes
    # it if the shop has one, which is also what prices a quote taken before the
    # shopper has said where the order is going.
    return next((zone for zone in zones if zone.is_fallback), None)


def serviceable(pincode):
    """Whether a pincode is refused outright, before any rate is considered.

    An unlisted pincode is served: the table holds exceptions, not a whitelist.
    """
    code = str(pincode or "").strip()
    if not code:
        return True
    row = PincodeServiceability.objects.filter(pincode=code).first()
    return True if row is None else row.serviceable


def options_for(lines, state, pincode="", subtotal_paise=0, profile=None):
    """Every rate this cart may be delivered under, cheapest first.

    A rate scoped to a category is offered only when the cart actually holds
    that category, and is weighed on those lines alone -- a spool does not grow
    dearer because a printer sits in the basket beside it.
    """
    if not serviceable(pincode):
        return [], None
    zone = zone_for(state, pincode, profile=profile)
    if zone is None:
        return [], None

    grams_by_category, total_grams = _grams_by_category(lines)
    subtotals = _subtotal_by_category(lines)
    offers = []
    rates = ShippingRate.objects.filter(zone=zone, is_active=True).select_related("category")
    for rate in rates:
        # Priced by a courier that has not been integrated yet. Never eligible,
        # rather than silently charging the flat amount beside it.
        if rate.kind == ShippingRate.Kind.CARRIER:
            continue
        if rate.category_id is not None:
            if rate.category_id not in grams_by_category:
                continue
            grams = grams_by_category[rate.category_id]
            measured_against = subtotals.get(rate.category_id, 0)
        else:
            grams = total_grams
            measured_against = subtotal_paise
        if not rate.covers(measured_against, grams):
            continue
        offers.append({
            "id": rate.id,
            "name": rate.name,
            "description": rate.description,
            "fee_paise": rate.fee_paise(measured_against),
            "min_delivery_days": rate.min_delivery_days,
            "max_delivery_days": rate.max_delivery_days,
        })
    offers.sort(key=lambda offer: (offer["fee_paise"], offer["name"]))
    return offers, zone


def _zone_named(name):
    return ShippingZone.objects.filter(name=name).first() if name else None


def _undeliverable():
    """One shape for every refusal, so callers never special-case the reason."""
    return {"fee_paise": None, "options": [], "zone": "", "groups": [], "parcels": [],
            "method": "", "min_delivery_days": None, "max_delivery_days": None,
            "estimate": None}


def quote_shipping(lines, state, pincode="", subtotal_paise=0, profile=None):
    """The delivery charge for a cart, and the choices behind it.

    A basket can span profiles -- a printer that ships by freight beside a spool
    that goes by post -- and those are genuinely separate parcels, so their
    charges add up rather than one swallowing the other. Within a profile the
    dearest eligible rate still carries that parcel.

    Every group has to be priceable. If one profile has no rate for this
    address the whole order is refused, because shipping half a basket and
    quietly dropping the rest is not an answer anybody asked for.

    A pincode override replaces the lot, which is what makes it an override:
    somewhere that costs a fixed sum however the basket is made up. Zero is a
    real override and means free.
    """
    if not serviceable(pincode):
        return _undeliverable()

    groups, unassignable = split_by_profile(lines)
    if unassignable or not groups:
        return _undeliverable()

    total, zones, every_option, parcels, priced = 0, [], [], [], True
    for group_profile, group_lines in groups:
        group_subtotal = sum(variant.price_paise * quantity for variant, quantity in group_lines)
        offers, zone = options_for(group_lines, state, pincode, group_subtotal, profile=group_profile)
        if not offers:
            priced = False
            break
        # The dearest applicable rate carries this parcel; see the note above.
        chosen = max(offers, key=lambda offer: offer["fee_paise"])
        total += chosen["fee_paise"]
        if zone is not None and zone.name not in zones:
            zones.append(zone.name)
        every_option.extend({**offer, "profile": group_profile.name} for offer in offers)
        parcels.append({
            "profile": group_profile.name,
            "zone": zone.name if zone else "",
            "method": chosen["name"],
            "fee_paise": chosen["fee_paise"],
            "min_delivery_days": chosen["min_delivery_days"],
            "max_delivery_days": chosen["max_delivery_days"],
        })

    if not priced:
        return _undeliverable()

    code = str(pincode or "").strip()
    if code:
        row = PincodeServiceability.objects.filter(pincode=code).first()
        if row is not None and row.serviceable and row.shipping_fee_override_paise is not None:
            total = row.shipping_fee_override_paise

    every_option.sort(key=lambda offer: (offer["fee_paise"], offer["name"]))
    # The order is complete when its slowest parcel lands, so the estimate the
    # customer is given is the latest of them, not the first to arrive.
    # Dates, worked out against the shop's own calendar. The slowest parcel's
    # zone governs, for the same reason its day count does: the order is not
    # complete until the last box lands.
    slowest = max(parcels, key=lambda parcel: parcel["max_delivery_days"] or 0, default=None)
    dated = estimate_for(_zone_named(slowest["zone"]) if slowest else None)
    mins = [p["min_delivery_days"] for p in parcels if p["min_delivery_days"] is not None]
    maxes = [p["max_delivery_days"] for p in parcels if p["max_delivery_days"] is not None]
    return {
        "fee_paise": total,
        "options": every_option,
        "zone": " + ".join(zones),
        "groups": [profile.name for profile, _ in groups],
        "parcels": parcels,
        "method": " + ".join(parcel["method"] for parcel in parcels),
        "min_delivery_days": max(mins) if mins else None,
        "max_delivery_days": max(maxes) if maxes else None,
        "estimate": dated,
    }


# ---------------------------------------------------------------------------
# Collection and local delivery
#
# Neither is a shipment. Nothing is handed to a courier, so neither consults a
# profile, a zone or a rate; they are offered beside posting as their own
# answers to "how does this reach the customer". A basket no courier will carry
# can still be collected, which is the point of having them.
# ---------------------------------------------------------------------------

def pickup_options():
    """Every counter a customer may collect from, cheapest possible: free."""
    return [{
        "mode": "pickup",
        "location_id": location.id,
        "name": f"Collect from {location.name}",
        "fee_paise": 0,
        "address": ", ".join(part for part in [location.address, location.city,
                                               location.state, location.pincode] if part),
        "hours": location.pickup_hours,
        "instructions": location.pickup_instructions,
        "ready_hours": location.pickup_ready_hours,
    } for location in StoreLocation.objects.filter(is_active=True, is_pickup_enabled=True)
                                           .order_by("-is_default_origin", "name", "id")]


def local_delivery_options(pincode, subtotal_paise):
    """The shop's own rounds, where they reach this address.

    A basket under the minimum is not offered the choice at all rather than
    shown it greyed out: the customer would have no way to act on it except by
    spending more, and the other options are still there.
    """
    offers = []
    rows = (LocalDeliverySettings.objects
            .filter(is_enabled=True, location__is_active=True)
            .select_related("location"))
    for settings in rows:
        if not settings.serves(pincode):
            continue
        if subtotal_paise < settings.minimum_order_paise:
            continue
        offers.append({
            "mode": "local",
            "location_id": settings.location_id,
            "name": settings.zone_name,
            "fee_paise": settings.charge_paise(subtotal_paise),
            "estimated_time": settings.estimated_time,
            "instructions": settings.instructions,
            "minimum_order_paise": settings.minimum_order_paise,
        })
    offers.sort(key=lambda offer: (offer["fee_paise"], offer["name"]))
    return offers


def delivery_modes(lines, state, pincode="", subtotal_paise=0):
    """Every way this basket can reach the customer, posting included.

    Posting may be refused while collection is not, so each answer stands on
    its own and `ship` carries its own `available` rather than the whole thing
    failing because one of three routes is shut.
    """
    posted = quote_shipping(lines, state, pincode, subtotal_paise)
    return {
        "ship": {**posted, "available": posted["fee_paise"] is not None},
        "local": local_delivery_options(pincode, subtotal_paise),
        "pickup": pickup_options(),
    }


def price_for_mode(mode, lines, state, pincode="", subtotal_paise=0, location_id=None):
    """What one chosen way of delivering actually costs, decided here.

    Called again when the order is placed, against the same rows the admin
    edits, so a mode or a charge posted by the browser is never taken on trust.
    Returns None when the choice is not on offer, which the caller turns into a
    plain refusal.
    """
    modes = delivery_modes(lines, state, pincode, subtotal_paise)

    def answer(**overrides):
        """Every key a caller reads, whichever way the order goes out."""
        return {**_undeliverable(), "mode": mode, "location_id": None, **overrides}

    if mode in {"pickup", "local"}:
        chosen = next((offer for offer in modes[mode]
                       if location_id is None or offer["location_id"] == location_id), None)
        if chosen is None:
            return None
        return answer(fee_paise=chosen["fee_paise"], method=chosen["name"],
                      location_id=chosen["location_id"])
    posted = modes["ship"]
    if not posted["available"]:
        return None
    return {**posted, "mode": "ship", "location_id": None}
