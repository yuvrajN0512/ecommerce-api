"""When an order will actually arrive, counted against the shop's own calendar.

A shop does not work in elapsed days. It works Monday to Saturday, closes on
public holidays, and stops collecting at a cutoff in the afternoon. "Three to
five days" therefore answers a different question from "which date", and it is
the date a customer plans around.

Everything here counts in **working days**: a day the shop is open and that is
not a holiday. Weekends and holidays are stepped over rather than counted, so
an order placed on Friday afternoon with one processing day leaves on Monday,
not on Saturday.

Dates are worked out in the shop's timezone (`settings.TIME_ZONE`), not the
server's and not the customer's. A shop in Chennai dispatches on Chennai's
clock whoever is looking at the page.
"""

from datetime import date as date_cls, timedelta

from django.utils import timezone

from .models import DeliveryEstimateRule, DeliveryHoliday


def holidays():
    """Every day the shop is shut, as a set of dates for quick membership."""
    return set(DeliveryHoliday.objects.values_list("date", flat=True))


def rule_for(zone):
    """The estimate rule that answers for this zone.

    A zone's own rule wins. Failing that the shop's general rule applies, and
    failing that there is none -- the caller then has no estimate to give,
    which is a better answer than inventing a date.
    """
    if zone is not None:
        own = DeliveryEstimateRule.objects.filter(zone=zone, is_active=True).first()
        if own is not None:
            return own
    return DeliveryEstimateRule.objects.filter(zone__isnull=True, is_active=True).first()


def is_working_day(day, open_weekdays, shut):
    return day.weekday() in open_weekdays and day not in shut


def next_working_day(day, open_weekdays, shut):
    """The first day on or after this one that the shop is actually open."""
    # Bounded so a rule saved with no open weekdays and every day a holiday
    # cannot spin: a fortnight of closure is already a configuration fault.
    for _ in range(366):
        if is_working_day(day, open_weekdays, shut):
            return day
        day += timedelta(days=1)
    return day


def add_working_days(start, count, open_weekdays, shut):
    """Move `count` working days past `start`, landing on an open day.

    Zero means "the first open day from here", which is what no processing time
    means: ready today if the shop is open, otherwise the moment it reopens.
    """
    day = next_working_day(start, open_weekdays, shut)
    moved = 0
    while moved < count:
        day = next_working_day(day + timedelta(days=1), open_weekdays, shut)
        moved += 1
    return day


def estimate_for(zone, placed_at=None):
    """Dispatch and arrival dates for an order going to this zone.

    Returns None when no rule covers it, rather than a guess. The caller shows
    the day counts it already has, or nothing at all.
    """
    rule = rule_for(zone)
    if rule is None:
        return None

    placed_at = placed_at or timezone.now()
    local = timezone.localtime(placed_at)
    start = local.date()
    # Past the cutoff is tomorrow's collection, which is the whole point of
    # printing "order before 2pm" on the page.
    if rule.cutoff_time is not None and local.time() >= rule.cutoff_time:
        start += timedelta(days=1)

    open_weekdays, shut = rule.open_weekdays, holidays()
    dispatch = add_working_days(start, rule.processing_days, open_weekdays, shut)
    earliest = add_working_days(dispatch, rule.min_transit_days, open_weekdays, shut)
    latest = add_working_days(dispatch, rule.max_transit_days, open_weekdays, shut)
    return {
        "dispatch_date": dispatch,
        "earliest_date": earliest,
        "latest_date": latest,
        "processing_days": rule.processing_days,
        "min_transit_days": rule.min_transit_days,
        "max_transit_days": rule.max_transit_days,
        "cutoff_time": rule.cutoff_time.isoformat(timespec="minutes") if rule.cutoff_time else "",
    }


def as_iso(estimate):
    """The same answer with dates as strings, ready to be sent to a browser."""
    if estimate is None:
        return None
    return {
        **estimate,
        "dispatch_date": estimate["dispatch_date"].isoformat(),
        "earliest_date": estimate["earliest_date"].isoformat(),
        "latest_date": estimate["latest_date"].isoformat(),
    }


def working_days_between(start, end, open_weekdays=None, shut=None):
    """How many working days separate two dates. Used by the reports."""
    if not isinstance(start, date_cls) or not isinstance(end, date_cls) or end < start:
        return 0
    open_weekdays = open_weekdays if open_weekdays is not None else [0, 1, 2, 3, 4, 5]
    shut = shut if shut is not None else holidays()
    count, day = 0, start
    while day < end:
        day += timedelta(days=1)
        if is_working_day(day, open_weekdays, shut):
            count += 1
    return count
