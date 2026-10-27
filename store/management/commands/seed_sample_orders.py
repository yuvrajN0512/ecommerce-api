"""Create sample guest orders so the dashboard, Orders and reporting have data.

Demonstration data only. Orders are spread over recent weeks across the order
statuses and payment methods, they consume stock through real StockMovement rows,
and their shipping is priced with the store's own state-based rates so the totals
agree with what checkout would charge. `--clear` removes them and returns the stock.
"""

import random
import uuid
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from store.models import Order, OrderItem, ReturnRequest, StockMovement, StoreSettings, Variant

MARKER = "[sample data]"

# name, mobile, city, state, pincode
CUSTOMERS = [
    ("Asha Ramesh", "9876543210", "Chennai", "Tamil Nadu", "600001"),
    ("Vikram Shetty", "9845012345", "Bengaluru", "Karnataka", "560001"),
    ("Meera Pillai", "9791234567", "Coimbatore", "Tamil Nadu", "641001"),
    ("Karthik Nair", "9820098200", "Mumbai", "Maharashtra", "400001"),
    ("Divya Lakshmi", "9843311220", "Madurai", "Tamil Nadu", "625001"),
    ("Rohan Mehta", "9811223344", "New Delhi", "Delhi", "110001"),
    ("Sneha Iyer", "9789456123", "Salem", "Tamil Nadu", "636001"),
    ("Arjun Das", "9830011223", "Kolkata", "West Bengal", "700001"),
    ("Priya Venkat", "9600112233", "Tiruchirappalli", "Tamil Nadu", "620001"),
    ("Imran Qureshi", "9898001122", "Ahmedabad", "Gujarat", "380001"),
]

# status, payment_method, payment_status, how many days ago, weight
PLAN = [
    ("delivered", "online", "paid", 41), ("delivered", "manual", "paid", 38),
    ("delivered", "manual", "paid", 34), ("delivered", "manual", "paid", 30),
    ("delivered", "online", "paid", 27), ("delivered", "online", "paid", 24),
    ("delivered", "manual", "paid", 21), ("delivered", "online", "paid", 18),
    ("delivered", "online", "paid", 16), ("delivered", "manual", "paid", 13),
    ("delivered", "online", "paid", 11), ("returned", "online", "paid", 20),
    ("refunded", "online", "refunded", 26), ("cancelled", "online", "failed", 15),
    ("shipped", "online", "paid", 6), ("shipped", "manual", "paid", 5),
    ("packed", "online", "paid", 4), ("packed", "manual", "paid", 3),
    ("processing", "online", "paid", 3), ("confirmed", "manual", "paid", 2),
    ("confirmed", "manual", "paid", 2), ("placed", "manual", "pending", 1),
    ("placed", "online", "pending", 1), ("placed", "manual", "pending", 0),
]


class Command(BaseCommand):
    help = "Create or remove sample guest orders for local development."

    def add_arguments(self, parser):
        parser.add_argument("--clear", action="store_true", help="Delete the sample orders and return their stock.")
        parser.add_argument("--seed", type=int, default=20260924, help="Random seed, so runs are reproducible.")

    def handle(self, *args, **options):
        if options["clear"]:
            return self.clear()

        existing = Order.objects.filter(staff_note__startswith=MARKER)
        if existing.exists():
            raise CommandError(
                f"{existing.count()} sample orders already exist. Run with --clear first to replace them."
            )

        variants = list(Variant.objects.select_related("product").filter(is_active=True, stock_on_hand__gt=0))
        if len(variants) < 5:
            raise CommandError("Not enough stocked variants. Import the catalogue first (manage.py import_3devolution).")

        settings = self.ensure_rates()
        random.seed(options["seed"])
        created = 0
        with transaction.atomic():
            for index, (status, method, payment_status, days_ago) in enumerate(PLAN):
                created += self.make_order(index, status, method, payment_status, days_ago, variants, settings)

        returns = self.build_returns()
        self.stdout.write(self.style.SUCCESS(f"Created {created} sample orders and {returns} return requests."))
        self.stdout.write("Demonstration data. Remove it with --clear before taking real orders.")

    def ensure_rates(self):
        """Give the store demonstration shipping rates only if none have been set."""
        settings = StoreSettings.current()
        if settings.standard_shipping_fee_paise == 0 and settings.home_state_shipping_fee_paise is None:
            settings.standard_shipping_fee_paise = 9900
            settings.home_state = "Tamil Nadu"
            settings.home_state_shipping_fee_paise = 4900
            settings.free_shipping_threshold_paise = 299900
            settings.save()
            self.stdout.write(
                "No shipping rates were set, so sample rates were applied: "
                "Tamil Nadu Rs 49, rest of India Rs 99, free over Rs 2,999. Change them on Shipping and delivery."
            )
        return settings

    def make_order(self, index, status, method, payment_status, days_ago, variants, settings):
        name, mobile, city, state, pincode = CUSTOMERS[index % len(CUSTOMERS)]
        placed_at = timezone.now() - timedelta(days=days_ago, hours=random.randint(0, 20), minutes=random.randint(0, 59))

        chosen, subtotal, lines = [], 0, []
        for variant in random.sample(variants, random.randint(1, 3)):
            if variant in chosen or variant.stock_on_hand < 1:
                continue
            quantity = min(random.randint(1, 2), variant.stock_on_hand)
            chosen.append(variant)
            line_total = variant.price_paise * quantity
            subtotal += line_total
            lines.append((variant, quantity, line_total))
        if not lines:
            return 0

        shipping = settings.shipping_fee_paise_for_state(state)
        if settings.free_shipping_threshold_paise and subtotal >= settings.free_shipping_threshold_paise:
            shipping = 0

        order = Order.objects.create(
            idempotency_key=uuid.uuid4(),
            request_hash=uuid.uuid4().hex,
            guest_name=name, mobile=mobile,
            street_address=f"{random.randint(2, 88)} {random.choice(['Gandhi', 'Bazaar', 'Lake View', 'Temple'])} Street",
            city=city, state=state, pincode=pincode,
            status=status, payment_method=method, payment_status=payment_status,
            subtotal_paise=subtotal, shipping_paise=shipping, total_paise=subtotal + shipping,
            whatsapp_opt_in=bool(index % 3),
            manual_payment_reference=f"NEFT/2026/{random.randint(1000, 9999)}" if method == "manual" else "",
            tracking_number=f"AWB{random.randint(10000000, 99999999)}" if status in {"shipped", "delivered", "returned"} else "",
            staff_note=f"{MARKER} demonstration order",
        )
        # created_at is auto_now_add, so backdate it after the insert.
        paid_at = placed_at + timedelta(days=2) if payment_status in {"paid", "refunded"} and status == "delivered" else (
            placed_at if payment_status in {"paid", "refunded"} else None
        )
        Order.objects.filter(pk=order.pk).update(created_at=placed_at, updated_at=placed_at, paid_at=paid_at)

        for variant, quantity, line_total in lines:
            OrderItem.objects.create(
                order=order, variant=variant, sku=variant.sku, name=variant.product.name,
                size=variant.size, color=variant.color,
                unit_price_paise=variant.price_paise, quantity=quantity, line_total_paise=line_total,
            )
            # Cancelled orders release their stock again, so only the rest consume it.
            if status != "cancelled":
                Variant.objects.filter(pk=variant.pk).update(stock_on_hand=variant.stock_on_hand - quantity)
                variant.stock_on_hand -= quantity
                StockMovement.objects.create(
                    variant=variant, delta=-quantity, reason=StockMovement.Reason.ORDER,
                    order=order, note=f"{MARKER} order {order.number}",
                )
        return 1

    def build_returns(self):
        """Give the Returns screen one request at each stage of the review flow."""
        stages = [
            (Order.Status.RETURNED, ReturnRequest.Status.RECEIVED, "Size ran small, sending back for a refund."),
            (Order.Status.REFUNDED, ReturnRequest.Status.REFUNDED, "Colour was not as expected."),
            (Order.Status.DELIVERED, ReturnRequest.Status.REQUESTED, "Sleeve seam came loose after one wash."),
        ]
        made = 0
        for status, return_status, reason in stages:
            order = Order.objects.filter(status=status, staff_note__startswith=MARKER, return_request__isnull=True).first()
            if not order:
                continue
            ReturnRequest.objects.create(
                order=order, reason=reason, status=return_status,
                staff_note=f"{MARKER} demonstration return",
            )
            made += 1
        return made

    def clear(self):
        orders = Order.objects.filter(staff_note__startswith=MARKER)
        if not orders.exists():
            self.stdout.write("No sample orders found.")
            return
        with transaction.atomic():
            movements = StockMovement.objects.filter(order__in=orders)
            # Put back exactly what these orders took.
            for movement in movements.select_related("variant"):
                Variant.objects.filter(pk=movement.variant_id).update(
                    stock_on_hand=movement.variant.stock_on_hand - movement.delta
                )
            counts = (orders.count(), movements.count())
            movements.delete()
            ReturnRequest.objects.filter(order__in=orders).delete()
            OrderItem.objects.filter(order__in=orders).delete()
            orders.delete()
        self.stdout.write(self.style.SUCCESS(f"Removed {counts[0]} sample orders and restored {counts[1]} stock movements."))
