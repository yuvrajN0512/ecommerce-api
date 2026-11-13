import uuid
import hashlib
import hmac
import json
from unittest.mock import patch
from io import BytesIO, StringIO
from tempfile import TemporaryDirectory
from datetime import date, datetime, time as dt_time, timedelta
from urllib.parse import parse_qs

from PIL import Image

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from .customer_auth import SESSION_KEY as CUSTOMER_SESSION_KEY
from .calendar import estimate_for
from .fulfilment import create_shipment, record_event, set_tracking
from .integrations import EMAIL_SUBJECTS, _order_email_html
from .services import change_order_status, queue_notification, restock_return, status_route
from .staff_auth import STAFF_SESSION_MINUTES
from .subcategories import seed_existing_subcategories
from .permissions import ALL_PERMISSIONS, ROLES
from .models import Category, Coupon, Customer, HomeBanner, DeliveryEstimateRule, DeliveryHoliday, LocalDeliverySettings, PincodeServiceability, OrderItem, Shipment, ShipmentItem, ShippingCarrier, ShippingPackage, ShippingProfile, ShippingProfileProduct, ShippingRate, ShippingZone, StoreLocation, NotificationEvent, Order, Product, ReturnRequest, StaffProfile, StockMovement, StoreSettings, Variant


# Every state the tests post from. A zone has to name where it reaches, and
# these fixtures deliver nationwide.
INDIAN_STATES_FOR_TESTS = ("Tamil Nadu", "Kerala", "Karnataka", "Delhi", "Maharashtra",
                           "West Bengal", "Andaman and Nicobar Islands")


class StoreAPITests(TestCase):
    def test_offer_strip_saves_without_an_image(self):
        owner = get_user_model().objects.create_superuser("strip-owner", password="test-only-password")
        self.client.force_authenticate(owner)
        offer = self.client.post("/api/v1/staff/banners/", {
            "placement": "offer", "title": "Free delivery", "subtitle": "Across India",
            "is_active": True,
        }, format="json")
        self.assertEqual(offer.status_code, 201, offer.data)
        self.assertFalse(HomeBanner.objects.get(pk=offer.data["id"]).image_url)
        self.client.force_authenticate(None)
        public = self.client.get("/api/v1/banners/?placement=offer")
        self.assertEqual(public.status_code, 200)
        self.assertEqual(public.data["results"][0]["title"], "Free delivery")

        self.client.force_authenticate(owner)
        hero = self.client.post("/api/v1/staff/banners/", {
            "placement": "hero", "title": "Hero without artwork",
        }, format="json")
        self.assertEqual(hero.status_code, 400)

    def test_preorder_badge_is_editable_without_bypassing_stock(self):
        owner = get_user_model().objects.create_superuser("badge-owner", password="test-only-password")
        self.client.force_authenticate(owner)
        response = self.client.patch(f"/api/v1/staff/products/{self.product.id}/",
                                     {"is_preorder": True}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        # force_authenticate(None) clears the session along with the staff user,
        # so the shopper signs in again before trying to buy.
        self.client.force_authenticate(None)
        self._sign_in()
        self.variant.stock_on_hand = 0
        self.variant.save(update_fields=["stock_on_hand"])
        public = self.client.get("/api/v1/products/").data["results"][0]
        self.assertTrue(public["is_preorder"])
        self.assertFalse(public["in_stock"])
        order = self.client.post("/api/v1/orders/", self.payload, format="json",
                                 HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        self.assertEqual(order.status_code, 409)
        self.assertEqual(Order.objects.count(), 0)

    def setUp(self):
        # DRF counts anonymous requests in the cache, which is not rolled back
        # between tests the way the database is. Without this the suite passes
        # or fails by ordering: enough earlier tests and a later one is throttled.
        cache.clear()
        self.client = APIClient()
        self.product = Product.objects.create(slug="linen-shirt", name="Linen Shirt", category="Shirts", brand="Yuvii", status="active")
        self.variant = Variant.objects.create(product=self.product, sku="YV-LIN-M", option_one="M", option_two="Ivory", price_paise=149900, stock_on_hand=3)
        # The settings row is a singleton pinned to pk=1 and a data migration
        # now seeds the storefront wording onto it, so it already exists here.
        StoreSettings.objects.update_or_create(pk=1, defaults=dict(
            checkout_enabled=True, manual_payment_enabled=True, tax_policy_confirmed=True))
        # Delivery is priced from zones now, so a shop that can take an order is
        # one with a zone covering the address and a rate inside it. This is the
        # new shape of "shipping costs 99 rupees".
        self.profile = ShippingProfile.objects.get(is_default=True)
        self.zone = ShippingZone.objects.create(
            profile=self.profile, name="India", is_fallback=True,
        )
        self.rate = ShippingRate.objects.create(
            zone=self.zone, name="Standard", kind=ShippingRate.Kind.FLAT, amount_paise=9900,
        )
        self.payload = {"items": [{"productId": "linen-shirt", "option": "M", "quantity": 2}], "pincode": "600001", "name": "Asha", "phone": "9876543210", "address": "12 Main Street", "city": "Chennai", "state": "Tamil Nadu", "payment_method": "manual", "whatsapp_opt_in": True}
        # Ordering needs a signed-in customer, so that is the resting state here.
        # The test that covers the gate signs out first.
        self.customer = self._sign_in()

    def test_coupon_and_free_shipping(self):
        Coupon.objects.create(code="YUVII10", kind="percent", value=10, minimum_order_paise=100000, usage_limit=1)
        payload = {**self.payload, "coupon_code": "YUVII10"}
        quoted = self.client.post("/api/v1/checkout/quote/", payload, format="json")
        self.assertEqual(quoted.status_code, 200, quoted.data)
        self.assertEqual(quoted.data["discount_paise"], 29980)
        placed = self.client.post("/api/v1/orders/", payload, format="json", HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        self.assertEqual(placed.status_code, 201, placed.data)
        self.assertEqual(Coupon.objects.get(code="YUVII10").times_used, 1)
        one_item = {**payload, "items": [{"productId": "linen-shirt", "option": "M", "quantity": 1}]}
        self.assertEqual(self.client.post("/api/v1/checkout/quote/", one_item, format="json").status_code, 400)
        # Free shipping is a property of the rate now, not a figure on the store.
        self.rate.free_over_paise = 100000
        self.rate.save(update_fields=["free_over_paise"])
        standard = self.client.post("/api/v1/checkout/quote/", {"items": [{"productId": "linen-shirt", "option": "M", "quantity": 1}], "pincode": "600001"}, format="json")
        self.assertEqual(standard.data["shipping_paise"], 0)

    def test_catalogue_and_quote(self):
        response = self.client.get("/api/v1/products/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["results"][0]["id"], "linen-shirt")
        response = self.client.post("/api/v1/checkout/quote/", {"items": self.payload["items"], "pincode": "600001"}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["total_paise"], 309700)
        self.assertTrue(response.data["manual_available"])
        nationwide = self.client.post("/api/v1/checkout/quote/", {"items": self.payload["items"], "pincode": "110001"}, format="json")
        self.assertEqual(nationwide.status_code, 200)
        self.assertEqual(nationwide.data["shipping_paise"], 9900)
        response = self.client.post("/api/v1/checkout/quote/", {"items": self.payload["items"], "pincode": "60001"}, format="json")
        self.assertEqual(response.status_code, 400)

    @patch("store.services.create_razorpay_order")
    def test_preorder_requires_manual_payment_and_does_not_expire(self, provider):
        self.product.is_preorder = True
        self.product.save(update_fields=["is_preorder"])
        # A preorder pays later even while pay later is off for regular orders.
        StoreSettings.objects.filter(pk=1).update(manual_payment_enabled=False)
        quoted = self.client.post("/api/v1/checkout/quote/", self.payload, format="json")
        self.assertTrue(quoted.data["manual_required"])
        self.assertTrue(quoted.data["manual_available"])
        self.assertFalse(quoted.data["online_available"])
        for method in ["online"]:
            rejected = self.client.post("/api/v1/orders/", {**self.payload, "payment_method": method},
                                        format="json", HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
            self.assertEqual(rejected.status_code, 400, rejected.data)
        key = str(uuid.uuid4())
        payload = {**self.payload, "payment_method": "manual"}
        accepted = self.client.post("/api/v1/orders/", payload, format="json", HTTP_IDEMPOTENCY_KEY=key)
        self.assertEqual(accepted.status_code, 201, accepted.data)
        order = Order.objects.get(number=accepted.data["number"])
        self.assertEqual(order.payment_status, Order.PaymentStatus.PENDING)
        self.assertIsNone(order.payment_expires_at)
        self.assertFalse(order.razorpay_order_id)
        self.assertTrue(NotificationEvent.objects.filter(order=order, event_type="order_placed").exists())
        retried = self.client.post("/api/v1/orders/", payload, format="json", HTTP_IDEMPOTENCY_KEY=key)
        self.assertEqual(retried.status_code, 200)
        self.assertEqual(Order.objects.count(), 1)
        provider.assert_not_called()

    def test_location_updates_are_public_and_require_staff(self):
        details = {"store_address": "12 Workshop Road\nChennai", "contact_phone": "9876543210",
                   "contact_email": "shop@example.com", "map_url": "https://maps.google.com/?q=Chennai"}
        denied = self.client.patch("/api/v1/staff/settings/", details, format="json")
        self.assertIn(denied.status_code, [401, 403])
        owner = get_user_model().objects.create_superuser("location-owner", password="test-only-password")
        self.client.force_authenticate(owner)
        saved = self.client.patch("/api/v1/staff/settings/", details, format="json")
        self.assertEqual(saved.status_code, 200, saved.data)
        public = self.client.get("/api/v1/policies/")
        for field, value in details.items():
            self.assertEqual(public.data[field], value)

    def test_published_category_creates_store_page(self):
        category = Category.objects.create(name="Summer Edit", slug="summer-edit", headline="Made for bright days", image_url="https://example.com/summer.jpg", is_active=True)
        self.product.category_ref = category
        self.product.save(update_fields=["category_ref", "updated_at"])
        page = self.client.get("/api/v1/categories/summer-edit/")
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.data["headline"], "Made for bright days")
        self.assertEqual(page.data["products"], ["linen-shirt"])

    def test_storefront_brand_subcategory_is_managed_without_moving_products(self):
        parent = Category.objects.create(name="Shirts", slug="shirts", is_active=True)
        child = Category.objects.create(name="Yuvii", slug="shirts-yuvii", parent=parent,
                                        brand_filter="Yuvii", is_active=True)
        self.product.category_ref = parent
        self.product.save(update_fields=["category_ref", "updated_at"])

        public = self.client.get(f"/api/v1/categories/{child.slug}/")
        self.assertEqual(public.status_code, 200)
        self.assertEqual(public.data["parent"], parent.id)
        self.assertEqual(public.data["products"], [self.product.slug])

        owner = get_user_model().objects.create_superuser("category-owner", password="test-only-password")
        self.client.force_authenticate(owner)
        admin = self.client.get("/api/v1/staff/categories/")
        row = next(item for item in admin.data["results"] if item["id"] == child.id)
        self.assertEqual(row["product_count"], 1)
        self.assertEqual(self.product.category_ref_id, parent.id)

    def test_existing_brand_subcategories_seed_only_once(self):
        parent = Category.objects.create(name="Shirts", slug="shirts", is_active=True)
        self.product.category_ref = parent
        self.product.save(update_fields=["category_ref", "updated_at"])
        seed_existing_subcategories(Category, Product)
        seed_existing_subcategories(Category, Product)
        child = Category.objects.get(parent=parent, name="Yuvii")
        self.assertEqual(child.brand_filter, "Yuvii")
        self.assertEqual(Category.objects.filter(parent=parent).count(), 1)
        self.product.refresh_from_db()
        self.assertEqual(self.product.category_ref_id, parent.id)

    def test_inventory_states_follow_the_order_lifecycle(self):
        """On hand, committed and available across place -> ship -> return.

        This is the whole point of the four-state model: the shelf count only
        moves when goods physically move, and availability reacts immediately.
        """
        order_response = self.client.post("/api/v1/orders/", self.payload, format="json",
                                          HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        self.assertEqual(order_response.status_code, 201, order_response.data)
        order = Order.objects.get()
        self.variant.refresh_from_db()
        self.assertEqual((self.variant.stock_on_hand, self.variant.committed, self.variant.available), (3, 2, 1))

        # The storefront must read availability, or it keeps selling committed units.
        option = self.client.get("/api/v1/products/").data["results"][0]["options"][0]
        self.assertTrue(option["in_stock"])

        # Staff record the payment before anything is packed.
        Order.objects.filter(pk=order.pk).update(payment_status=Order.PaymentStatus.PAID)
        change_order_status(order.id, Order.Status.PACKED)
        self.variant.refresh_from_db()
        self.assertEqual((self.variant.stock_on_hand, self.variant.committed), (3, 2))
        change_order_status(order.id, Order.Status.SHIPPED, tracking_number="TRK-1")
        self.variant.refresh_from_db()
        # Shipped: the units have left, so they are no longer committed either.
        self.assertEqual((self.variant.stock_on_hand, self.variant.committed, self.variant.available), (1, 0, 1))
        self.assertEqual(StockMovement.objects.filter(reason=StockMovement.Reason.ORDER).count(), 1)

        change_order_status(order.id, Order.Status.DELIVERED)
        request = ReturnRequest.objects.create(order=order, reason="Wrong size")
        restock_return(request)
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.stock_on_hand, 3)
        # Restocking twice would invent stock, so a second call does nothing.
        restock_return(request)
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.stock_on_hand, 3)

    def test_cancelling_an_unshipped_order_releases_without_restocking(self):
        """A cancelled order never shipped, so there is nothing to put back.

        The old flow deducted at placement and added back on cancellation. Both
        halves are gone: dropping out of UNFULFILLED_STATUSES releases the
        commitment on its own, and inventing a restock movement here would
        double the stock of every cancelled order.
        """
        self.client.post("/api/v1/orders/", self.payload, format="json", HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        order = Order.objects.get()
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.available, 1)
        change_order_status(order.id, Order.Status.CANCELLED)
        self.variant.refresh_from_db()
        self.assertEqual((self.variant.stock_on_hand, self.variant.committed, self.variant.available), (3, 0, 3))
        self.assertEqual(StockMovement.objects.count(), 0)

    def test_damaged_stock_is_unavailable_but_still_on_hand(self):
        """Damage does not leave the warehouse; it stops being sellable."""
        staff = get_user_model().objects.create_user("inv_staff", password="secret", is_staff=True, is_superuser=True)
        self.client.force_authenticate(staff)
        damaged = self.client.post(f"/api/v1/staff/variants/{self.variant.id}/adjust/",
                                   {"delta": -1, "reason": "damage", "note": "Crushed in transit"}, format="json")
        self.assertEqual(damaged.status_code, 200, damaged.data)
        self.variant.refresh_from_db()
        self.assertEqual((self.variant.stock_on_hand, self.variant.unavailable, self.variant.available), (3, 1, 2))
        released = self.client.post(f"/api/v1/staff/variants/{self.variant.id}/adjust/",
                                    {"delta": 1, "reason": "release", "note": "Inspected, fine"}, format="json")
        self.assertEqual(released.status_code, 200, released.data)
        self.variant.refresh_from_db()
        self.assertEqual((self.variant.unavailable, self.variant.available), (0, 3))

    def test_committed_units_cannot_be_written_off_or_removed(self):
        """Stock promised to an unshipped order is not free to take away."""
        self.client.post("/api/v1/orders/", self.payload, format="json", HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        staff = get_user_model().objects.create_user("inv_staff2", password="secret", is_staff=True, is_superuser=True)
        self.client.force_authenticate(staff)
        # 3 on hand, 2 committed: only one unit is genuinely free.
        for payload in ({"delta": -2, "reason": "damage", "note": "Write off"},
                        {"delta": -2, "reason": "correction", "note": "Recount"}):
            response = self.client.post(f"/api/v1/staff/variants/{self.variant.id}/adjust/", payload, format="json")
            self.assertEqual(response.status_code, 409, response.data)
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.stock_on_hand, 3)

    def test_guest_order_is_idempotent_and_commits_stock(self):
        """Placing an order commits units; it does not take them off the shelf.

        On hand only falls when the parcel ships, so a placed order leaves the
        warehouse count alone and shows up as committed instead.
        """
        key = str(uuid.uuid4())
        first = self.client.post("/api/v1/orders/", self.payload, format="json", HTTP_IDEMPOTENCY_KEY=key)
        self.assertEqual(first.status_code, 201, first.data)
        second = self.client.post("/api/v1/orders/", self.payload, format="json", HTTP_IDEMPOTENCY_KEY=key)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(Order.objects.count(), 1)
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.stock_on_hand, 3)
        self.assertEqual(self.variant.committed, 2)
        self.assertEqual(self.variant.available, 1)
        # Nothing physically moved, so nothing is written to the audit trail.
        self.assertEqual(StockMovement.objects.count(), 0)
        # One event per channel now, so the order is announced once on each.
        self.assertEqual(
            sorted(NotificationEvent.objects.values_list("event_type", "channel")),
            [("order_placed", "email"), ("order_placed", "whatsapp")])
        changed = {**self.payload, "name": "Other"}
        self.assertEqual(self.client.post("/api/v1/orders/", changed, format="json", HTTP_IDEMPOTENCY_KEY=key).status_code, 409)

    def test_checkout_with_category_preserves_stock_locking(self):
        self.product.category_ref = Category.objects.create(name="Shirts", slug="shirts")
        self.product.save(update_fields=["category_ref"])
        response = self.client.post("/api/v1/orders/", self.payload, format="json",
                                    HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        self.assertEqual(response.status_code, 201, response.data)
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.stock_on_hand, 3)
        self.assertEqual(self.variant.available, 1)
        self.assertEqual(Order.objects.count(), 1)

    def test_cod_order_does_not_require_delivery_zone(self):
        payload = {**self.payload, "pincode": "110001", "city": "Delhi", "state": "Delhi"}
        response = self.client.post("/api/v1/orders/", payload, format="json", HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(Order.objects.get().pincode, "110001")

    def test_manual_payment_is_refused_until_the_owner_enables_it(self):
        StoreSettings.objects.filter(pk=1).update(manual_payment_enabled=False)
        payload = {**self.payload, "payment_method": "manual"}
        quote = self.client.post("/api/v1/checkout/quote/", {"items": self.payload["items"], "pincode": "600001"}, format="json")
        self.assertFalse(quote.data["manual_available"])
        response = self.client.post("/api/v1/orders/", payload, format="json", HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(Order.objects.count(), 0)

    def test_reserved_product_withdraws_online_payment(self):
        """A reserved product is collected by hand, so online is not offered.

        Pay-later is offered for it even with the shop-wide setting off: ticking
        Reserve is itself the decision to collect this one by hand, and without
        that the product could not be bought at all.
        """
        StoreSettings.objects.filter(pk=1).update(manual_payment_enabled=False)
        self.product.is_reserve = True
        self.product.save(update_fields=["is_reserve"])
        with patch.dict("os.environ", {"RAZORPAY_KEY_ID": "rzp_test_local", "RAZORPAY_KEY_SECRET": "test-secret"}):
            quote = self.client.post("/api/v1/checkout/quote/",
                                     {"items": self.payload["items"], "pincode": "600001"}, format="json")
        self.assertTrue(quote.data["reserve_required"])
        # Withdrawn by the reserved product, not by missing Razorpay keys.
        self.assertFalse(quote.data["online_available"])
        self.assertTrue(quote.data["manual_available"])

        online = self.client.post("/api/v1/orders/", {**self.payload, "payment_method": "online"},
                                  format="json", HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        self.assertEqual(online.status_code, 400)
        self.assertEqual(Order.objects.count(), 0)

        manual = self.client.post("/api/v1/orders/", {**self.payload, "payment_method": "manual"},
                                  format="json", HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        self.assertEqual(manual.status_code, 201, manual.data)
        self.assertEqual(Order.objects.get().payment_method, Order.PaymentMethod.MANUAL)

    def test_reserved_product_is_never_sold_out(self):
        """Reserve is ordered ahead of the stock, not out of it.

        With no units on hand the storefront must still offer it, and checkout
        must take the order -- otherwise the shelf and the till disagree and
        the order Reserve exists to take is refused at the last step.
        """
        for variant in self.product.variants.all():
            variant.stock_on_hand = 0
            variant.save(update_fields=["stock_on_hand"])

        sold_out = self.client.get(f"/api/v1/products/{self.product.slug}/").data
        self.assertFalse(sold_out["in_stock"])
        self.assertFalse(any(option["in_stock"] for option in sold_out["options"]))

        self.product.is_reserve = True
        self.product.save(update_fields=["is_reserve"])

        reserved = self.client.get(f"/api/v1/products/{self.product.slug}/").data
        self.assertTrue(reserved["in_stock"])
        self.assertTrue(all(option["in_stock"] for option in reserved["options"]))

        # And the order is actually accepted, with nothing on the shelf.
        placed = self.client.post("/api/v1/orders/", {**self.payload, "payment_method": "manual"},
                                  format="json", HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        self.assertEqual(placed.status_code, 201, placed.data)

    def test_unreserved_product_is_still_refused_when_sold_out(self):
        """The oversell guard is lifted for reserved products only."""
        for variant in self.product.variants.all():
            variant.stock_on_hand = 0
            variant.save(update_fields=["stock_on_hand"])
        StoreSettings.objects.filter(pk=1).update(manual_payment_enabled=True)
        refused = self.client.post("/api/v1/orders/", {**self.payload, "payment_method": "manual"},
                                   format="json", HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        self.assertEqual(refused.status_code, 409)
        self.assertEqual(Order.objects.count(), 0)

    def test_unreserved_product_keeps_online_payment(self):
        """The rule is carried by the product, not switched on for the shop."""
        with patch.dict("os.environ", {"RAZORPAY_KEY_ID": "rzp_test_local", "RAZORPAY_KEY_SECRET": "test-secret"}):
            quote = self.client.post("/api/v1/checkout/quote/",
                                     {"items": self.payload["items"], "pincode": "600001"}, format="json")
        self.assertFalse(quote.data["reserve_required"])
        self.assertTrue(quote.data["online_available"])

    def test_manual_payment_order_waits_for_staff_to_collect(self):
        StoreSettings.objects.filter(pk=1).update(manual_payment_enabled=True)
        quote = self.client.post("/api/v1/checkout/quote/", {"items": self.payload["items"], "pincode": "600001"}, format="json")
        self.assertTrue(quote.data["manual_available"])
        payload = {**self.payload, "payment_method": "manual"}
        response = self.client.post("/api/v1/orders/", payload, format="json", HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        self.assertEqual(response.status_code, 201, response.data)
        order = Order.objects.get()
        self.assertEqual(order.payment_method, Order.PaymentMethod.MANUAL)
        self.assertEqual(order.payment_status, Order.PaymentStatus.PENDING)
        # The team collects payment by phone, so the order neither expires nor
        # goes to Razorpay, and the customer is told it was received.
        self.assertIsNone(order.payment_expires_at)
        self.assertIsNone(order.razorpay_order_id)
        self.assertNotIn("razorpay_order_id", response.data)
        self.assertTrue(NotificationEvent.objects.filter(order=order, event_type="order_placed").exists())

        staff = get_user_model().objects.create_superuser("manual-owner", password="test-only-password")
        self.client.force_authenticate(staff)
        blocked = self.client.post(f"/api/v1/staff/orders/{order.id}/transition/", {"status": "confirmed"}, format="json")
        self.assertEqual(blocked.status_code, 409)
        paid = self.client.post(f"/api/v1/staff/orders/{order.id}/record-manual-payment/", {"reference": "UPI 4321"}, format="json")
        self.assertEqual(paid.status_code, 200, paid.data)
        self.assertEqual(paid.data["payment_status"], "paid")
        self.assertEqual(paid.data["manual_payment_reference"], "UPI 4321")
        confirmed = self.client.post(f"/api/v1/staff/orders/{order.id}/transition/", {"status": "confirmed"}, format="json")
        self.assertEqual(confirmed.status_code, 200, confirmed.data)

    def test_staff_customer_list_masks_mobile_and_detail_shows_history(self):
        response = self.client.post("/api/v1/orders/", self.payload, format="json", HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        self.assertEqual(response.status_code, 201, response.data)
        order = Order.objects.get()
        order.payment_status = Order.PaymentStatus.PAID
        order.save(update_fields=["payment_status", "updated_at"])
        self.assertEqual(self.client.get("/api/v1/staff/customers/").status_code, 403)
        staff = get_user_model().objects.create_user("customer_support", password="secret", is_staff=True)
        self.client.force_authenticate(staff)
        listing = self.client.get("/api/v1/staff/customers/?search=Asha")
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(listing.data[0]["masked_mobile"], "******3210")
        self.assertEqual(listing.data[0]["collected_paise"], order.total_paise)
        detail = self.client.get(f"/api/v1/staff/customers/{order.mobile}/")
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.data["mobile"], order.mobile)
        self.assertEqual(detail.data["orders"][0]["number"], order.number)
        self.assertEqual(detail.data["addresses"][0]["pincode"], "600001")

    def test_order_without_whatsapp_consent_creates_no_message(self):
        payload = {**self.payload, "whatsapp_opt_in": False}
        response = self.client.post("/api/v1/orders/", payload, format="json", HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        self.assertEqual(response.status_code, 201, response.data)
        self.assertFalse(Order.objects.get().whatsapp_opt_in)
        # No WhatsApp message, but the emailed confirmation still goes out: the
        # two are separate channels, and declining one does not decline the other.
        self.assertEqual(NotificationEvent.objects.filter(channel="whatsapp").count(), 0)
        self.assertEqual(NotificationEvent.objects.filter(channel="email").count(), 1)

    # Keys in a developer's .env would otherwise send this to Razorpay.
    @patch.dict("os.environ", {"RAZORPAY_KEY_ID": "", "RAZORPAY_KEY_SECRET": ""})
    def test_stock_and_payment_gates(self):
        oversized = {**self.payload, "items": [{"productId": "linen-shirt", "option": "M", "quantity": 4}]}
        self.assertEqual(self.client.post("/api/v1/orders/", oversized, format="json", HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4())).status_code, 409)
        online = {**self.payload, "payment_method": "online"}
        self.assertEqual(self.client.post("/api/v1/orders/", online, format="json", HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4())).status_code, 503)

    @patch("store.views.fetch_razorpay_payment")
    @patch("store.services.create_razorpay_order", return_value="order_test123")
    def test_online_payment_requires_valid_signature_and_capture(self, create, fetch):
        online = {**self.payload, "payment_method": "online"}
        with patch.dict("os.environ", {"RAZORPAY_KEY_ID": "rzp_test_local", "RAZORPAY_KEY_SECRET": "test-secret"}):
            started = self.client.post("/api/v1/orders/", online, format="json", HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
            self.assertEqual(started.status_code, 201, started.data)
            self.assertEqual(started.data["payment_status"], "pending")
            self.assertEqual(started.data["razorpay_order_id"], "order_test123")
            order = Order.objects.get()
            staff = get_user_model().objects.create_user("payment_staff", password="secret", is_staff=True)
            self.client.force_authenticate(staff)
            self.assertEqual(self.client.post(f"/api/v1/staff/orders/{order.id}/transition/", {"status": "confirmed"}, format="json").status_code, 409)
            self.assertEqual(self.client.post(f"/api/v1/staff/orders/{order.id}/transition/", {"status": "cancelled"}, format="json").status_code, 409)
            self.client.force_authenticate(user=None)
            payload = {"razorpay_order_id": "order_test123", "razorpay_payment_id": "pay_test123", "razorpay_signature": "wrong"}
            self.assertEqual(self.client.post("/api/v1/payments/razorpay/verify/", payload, format="json").status_code, 400)
            payload["razorpay_signature"] = hmac.new(b"test-secret", b"order_test123|pay_test123", hashlib.sha256).hexdigest()
            fetch.return_value = {"id": "pay_test123", "order_id": "order_test123", "status": "captured", "currency": "INR", "amount": order.total_paise}
            verified = self.client.post("/api/v1/payments/razorpay/verify/", payload, format="json")
            self.assertEqual(verified.status_code, 200, verified.data)
            order.refresh_from_db()
            self.assertEqual(order.payment_status, "paid")
            # Announced once per channel, and exactly once per channel: the
            # webhook is retried by Razorpay, so duplicates here would mean
            # duplicate messages to the customer.
            self.assertEqual(
                sorted(NotificationEvent.objects.filter(order=order, event_type="payment_received")
                       .values_list("channel", flat=True)), ["email", "whatsapp"])
            self.assertEqual(self.client.post("/api/v1/payments/razorpay/verify/", payload, format="json").status_code, 200)

    def test_guest_return_request_and_cod_refund_record(self):
        order_response = self.client.post("/api/v1/orders/", self.payload, format="json", HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        order = Order.objects.get(public_id=order_response.data["order_id"])
        order.status = Order.Status.DELIVERED
        order.save()
        form = {"order_number": order.number, "mobile": order.mobile, "reason": "Wrong size"}
        created = self.client.post("/api/v1/returns/request/", form, format="json")
        self.assertEqual(created.status_code, 201, created.data)
        # A mobile that does not match the order must not reach it.
        self.assertEqual(self.client.post("/api/v1/returns/request/",
                                          {**form, "mobile": "9876543211"}, format="json").status_code, 400)
        status = self.client.post("/api/v1/returns/status/",
                                  {"order_number": order.number, "mobile": order.mobile}, format="json")
        self.assertEqual(status.status_code, 200, status.data)
        self.assertEqual(status.data["status"], "requested")
        self.assertEqual(self.client.post("/api/v1/returns/request/", form, format="json").status_code, 200)
        item = ReturnRequest.objects.get()
        staff = get_user_model().objects.create_user("returns", password="secret", is_staff=True)
        self.client.force_authenticate(staff)
        summary = self.client.get("/api/v1/staff/return-summary/")
        self.assertEqual(summary.status_code, 200)
        self.assertEqual(summary.data["breakdown"]["requested"]["count"], 1)
        self.assertEqual(self.client.get("/api/v1/staff/returns/?status=requested&search=Wrong").data["count"], 1)
        for target in ["approved", "received"]:
            self.assertEqual(self.client.post(f"/api/v1/staff/returns/{item.id}/transition/", {"status": target}, format="json").status_code, 200)
        refunded = self.client.post(f"/api/v1/staff/returns/{item.id}/refund/", {"manual_reference": "BANK-123"}, format="json")
        self.assertEqual(refunded.status_code, 200, refunded.data)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")

    @patch("store.views.refund_razorpay_payment")
    @patch("store.views.fetch_razorpay_payment")
    @patch("store.services.create_razorpay_order", return_value="order_mock_refund")
    def test_mock_online_webhook_to_return_and_refund(self, create, fetch, refund):
        with patch.dict("os.environ", {"RAZORPAY_KEY_ID": "rzp_test_local", "RAZORPAY_KEY_SECRET": "test-secret", "RAZORPAY_WEBHOOK_SECRET": "webhook-secret"}):
            online = {**self.payload, "payment_method": "online"}
            started = self.client.post("/api/v1/orders/", online, format="json", HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
            self.assertEqual(started.status_code, 201, started.data)
            order = Order.objects.get()
            self.assertEqual(order.payment_status, "pending")
            self.variant.refresh_from_db()
            # Committed, not shipped, so the shelf count is untouched.
            self.assertEqual(self.variant.stock_on_hand, 3)
            self.assertEqual(self.variant.available, 1)

            def webhook(event):
                body = json.dumps(event, separators=(",", ":")).encode()
                signature = hmac.new(b"webhook-secret", body, hashlib.sha256).hexdigest()
                return self.client.post("/api/v1/payments/razorpay/webhook/", body, content_type="application/json", HTTP_X_RAZORPAY_SIGNATURE=signature)

            payment = {"id": "pay_mock_refund", "order_id": "order_mock_refund", "status": "captured", "currency": "INR", "amount": order.total_paise}
            event = {"event": "payment.captured", "payload": {"payment": {"entity": payment}}}
            self.assertEqual(self.client.post("/api/v1/payments/razorpay/webhook/", json.dumps(event), content_type="application/json", HTTP_X_RAZORPAY_SIGNATURE="bad").status_code, 403)
            self.assertEqual(webhook(event).status_code, 200)
            self.assertEqual(webhook(event).status_code, 200)
            order.refresh_from_db()
            self.assertEqual(order.payment_status, "paid")
            self.assertEqual(order.razorpay_payment_id, "pay_mock_refund")

            order.status = Order.Status.DELIVERED
            order.save(update_fields=["status"])
            created = self.client.post("/api/v1/returns/request/", {"order_number": order.number, "mobile": order.mobile, "reason": "Wrong size"}, format="json")
            self.assertEqual(created.status_code, 201, created.data)
            item = ReturnRequest.objects.get()
            staff = get_user_model().objects.create_user("refund_staff", password="secret", is_staff=True)
            self.client.force_authenticate(staff)
            for target in ("approved", "received"):
                self.assertEqual(self.client.post(f"/api/v1/staff/returns/{item.id}/transition/", {"status": target}, format="json").status_code, 200)
            refund.return_value = {"id": "rfnd_mock_1", "amount": order.total_paise, "status": "pending"}
            requested = self.client.post(f"/api/v1/staff/returns/{item.id}/refund/", format="json")
            self.assertEqual(requested.status_code, 200, requested.data)
            refund.assert_called_once_with("pay_mock_refund", order.total_paise, f"return-{item.id}")
            self.client.force_authenticate(user=None)
            completed = {"event": "refund.processed", "payload": {"refund": {"entity": {"id": "rfnd_mock_1", "amount": order.total_paise, "status": "processed"}}}}
            self.assertEqual(webhook(completed).status_code, 200)
            order.refresh_from_db()
            item.refresh_from_db()
            self.assertEqual(order.payment_status, "refunded")
            self.assertEqual(item.status, "refunded")

    @patch("store.views.refund_razorpay_payment")
    @patch("store.views.fetch_razorpay_order_payments", return_value=[])
    @patch("store.views.fetch_razorpay_order")
    @patch("store.services.create_razorpay_order", return_value="order_mock_close")
    def test_pending_payment_review_release_and_late_refund(self, create, fetch_order, fetch_payments, refund):
        with patch.dict("os.environ", {"RAZORPAY_KEY_ID": "rzp_test_local", "RAZORPAY_KEY_SECRET": "test-secret", "RAZORPAY_WEBHOOK_SECRET": "webhook-secret"}):
            started = self.client.post("/api/v1/orders/", {**self.payload, "payment_method": "online"}, format="json", HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
            self.assertEqual(started.status_code, 201)
            order = Order.objects.get()
            order.payment_expires_at = timezone.now() - timedelta(days=8)
            order.save(update_fields=["payment_expires_at"])
            fetch_order.return_value = {"id": "order_mock_close", "amount": order.total_paise, "currency": "INR", "status": "created", "attempts": 0, "amount_paid": 0}
            staff = get_user_model().objects.create_user("payment_review", password="secret", is_staff=True)
            self.client.force_authenticate(staff)
            reviewed = self.client.post(f"/api/v1/staff/orders/{order.id}/review_payment/")
            self.assertEqual(reviewed.status_code, 200, reviewed.data)
            self.assertTrue(reviewed.data["can_close"])
            fetch_order.return_value["attempts"] = 1
            self.assertEqual(self.client.post(f"/api/v1/staff/orders/{order.id}/close_unpaid/").status_code, 400)
            fetch_order.return_value["attempts"] = 0
            closed = self.client.post(f"/api/v1/staff/orders/{order.id}/close_unpaid/")
            self.assertEqual(closed.status_code, 200, closed.data)
            self.assertEqual(self.client.post(f"/api/v1/staff/orders/{order.id}/close_unpaid/").status_code, 409)
            self.variant.refresh_from_db()
            self.assertEqual(self.variant.stock_on_hand, 3)
            self.client.force_authenticate(user=None)
            payment = {"id": "pay_late", "order_id": "order_mock_close", "status": "captured", "currency": "INR", "amount": order.total_paise}
            body = json.dumps({"event": "payment.captured", "payload": {"payment": {"entity": payment}}}).encode()
            signature = hmac.new(b"webhook-secret", body, hashlib.sha256).hexdigest()
            refund.return_value = {"id": "rfnd_late", "amount": order.total_paise, "status": "pending"}
            self.assertEqual(self.client.post("/api/v1/payments/razorpay/webhook/", body, content_type="application/json", HTTP_X_RAZORPAY_SIGNATURE=signature).status_code, 200)
            self.assertEqual(self.client.post("/api/v1/payments/razorpay/webhook/", body, content_type="application/json", HTTP_X_RAZORPAY_SIGNATURE=signature).status_code, 200)
            refund.assert_called_once()
            order.refresh_from_db()
            self.assertEqual(order.late_refund_id, "rfnd_late")
            self.assertEqual(order.status, "cancelled")

    @patch("store.whatsapp.urlopen")
    def test_mock_whatsapp_template_send_and_signed_status(self, urlopen):
        placed = self.client.post("/api/v1/orders/", self.payload, format="json", HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        self.assertEqual(placed.status_code, 201)
        event = NotificationEvent.objects.get(event_type="order_placed", channel="whatsapp")
        with patch.dict("os.environ", {"WHATSAPP_GRAPH_VERSION": "v23.0", "WHATSAPP_PHONE_NUMBER_ID": "123456", "WHATSAPP_ACCESS_TOKEN": "mock-access", "WHATSAPP_TEMPLATE_ORDER_PLACED": "yuvii_order_placed", "WHATSAPP_APP_SECRET": "mock-app-secret", "WHATSAPP_VERIFY_TOKEN": "mock-verify"}):
            self.assertEqual(self.client.get("/api/v1/notifications/whatsapp/webhook/?hub.mode=subscribe&hub.verify_token=wrong&hub.challenge=abc").status_code, 403)
            challenge = self.client.get("/api/v1/notifications/whatsapp/webhook/?hub.mode=subscribe&hub.verify_token=mock-verify&hub.challenge=abc")
            self.assertEqual(challenge.content, b"abc")
            call_command("send_whatsapp")
            event.refresh_from_db()
            self.assertEqual(event.status, "pending")
            urlopen.return_value.__enter__.return_value = BytesIO(b'{"messages":[{"id":"wamid.mock1"}]}')
            call_command("send_whatsapp", send=True)
            event.refresh_from_db()
            self.assertEqual(event.status, "submitted")
            request = urlopen.call_args.args[0]
            payload = json.loads(request.data)
            self.assertEqual(payload["to"], "919876543210")
            self.assertEqual(payload["template"]["name"], "yuvii_order_placed")
            self.assertEqual(payload["template"]["components"][0]["parameters"][0]["text"], event.order.number)
            update = {"object": "whatsapp_business_account", "entry": [{"changes": [{"value": {"statuses": [{"id": "wamid.mock1", "status": "delivered"}]}}]}]}
            body = json.dumps(update).encode()
            self.assertEqual(self.client.post("/api/v1/notifications/whatsapp/webhook/", body, content_type="application/json", HTTP_X_HUB_SIGNATURE_256="sha256=bad").status_code, 403)
            signature = "sha256=" + hmac.new(b"mock-app-secret", body, hashlib.sha256).hexdigest()
            self.assertEqual(self.client.post("/api/v1/notifications/whatsapp/webhook/", body, content_type="application/json", HTTP_X_HUB_SIGNATURE_256=signature).status_code, 200)
            event.refresh_from_db()
            self.assertEqual(event.status, "delivered")

            stop = {"object": "whatsapp_business_account", "entry": [{"changes": [{"value": {"messages": [{"from": "919876543210", "text": {"body": "STOP"}}]}}]}]}
            body = json.dumps(stop).encode()
            signature = "sha256=" + hmac.new(b"mock-app-secret", body, hashlib.sha256).hexdigest()
            self.assertEqual(self.client.post("/api/v1/notifications/whatsapp/webhook/", body, content_type="application/json", HTTP_X_HUB_SIGNATURE_256=signature).status_code, 200)
            event.order.refresh_from_db()
            self.assertFalse(event.order.whatsapp_opt_in)

    def test_whatsapp_stop_suppresses_only_whatsapp_events(self):
        placed = self.client.post("/api/v1/orders/", self.payload, format="json",
                                  HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        self.assertEqual(placed.status_code, 201)
        order = Order.objects.get()
        self.assertEqual(set(order.notifications.values_list("channel", flat=True)), {"whatsapp", "email"})

        stop = {"object": "whatsapp_business_account", "entry": [{"changes": [{"value": {
            "messages": [{"from": "919876543210", "text": {"body": "STOP"}}]
        }}]}]}
        body = json.dumps(stop).encode()
        signature = "sha256=" + hmac.new(b"mock-app-secret", body, hashlib.sha256).hexdigest()
        with patch.dict("os.environ", {"WHATSAPP_APP_SECRET": "mock-app-secret"}):
            response = self.client.post("/api/v1/notifications/whatsapp/webhook/", body,
                                        content_type="application/json", HTTP_X_HUB_SIGNATURE_256=signature)
        self.assertEqual(response.status_code, 200)
        order.refresh_from_db()
        self.assertFalse(order.whatsapp_opt_in)
        self.assertEqual(dict(order.notifications.values_list("channel", "status")),
                         {"whatsapp": "suppressed", "email": "pending"})

    # The worker refuses to drain the queue until the Meta account is configured, so
    # reaching the provider at all is now a precondition for this failure path.
    @patch("store.management.commands.send_whatsapp.whatsapp_configured", return_value=True)
    @patch("store.management.commands.send_whatsapp.send_template", side_effect=RuntimeError("network timeout"))
    def test_uncertain_whatsapp_submission_requires_review(self, send, _configured):
        self.client.post("/api/v1/orders/", self.payload, format="json", HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        call_command("send_whatsapp", send=True)
        # The order queues an email event too; this test is about the WhatsApp one.
        event = NotificationEvent.objects.get(channel="whatsapp")
        self.assertEqual(event.status, "review")
        # The email is untouched by the WhatsApp worker, so it is still waiting.
        self.assertEqual(NotificationEvent.objects.get(channel="email").status, "pending")
        call_command("send_whatsapp", send=True)
        self.assertEqual(send.call_count, 1)

    def test_staff_only_and_cancel_restock(self):
        self.assertEqual(self.client.get("/api/v1/staff/dashboard/").status_code, 403)
        order_response = self.client.post("/api/v1/orders/", self.payload, format="json", HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        order = Order.objects.get(public_id=order_response.data["order_id"])
        user = get_user_model().objects.create_user("owner", password="secret", is_staff=True)
        self.client.force_authenticate(user)
        response = self.client.post(f"/api/v1/staff/orders/{order.id}/transition/", {"status": "cancelled"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.stock_on_hand, 3)
        self.assertEqual(self.client.post(f"/api/v1/staff/orders/{order.id}/transition/", {"status": "cancelled"}, format="json").status_code, 409)

    def test_staff_session_login(self):
        get_user_model().objects.create_user("owner", password="secret", is_staff=True)
        self.assertEqual(self.client.get("/api/v1/staff/session/").status_code, 401)
        response = self.client.post("/api/v1/staff/login/", {"username": "owner", "password": "secret"}, format="json")
        self.assertEqual(response.status_code, 200)
        expiry = datetime.fromisoformat(response.json()["expires_at"])
        # Read from the setting rather than repeating the number, so changing how
        # long a shift lasts does not fail a test that is not about the length.
        window = timedelta(minutes=STAFF_SESSION_MINUTES)
        self.assertLessEqual(expiry - timezone.now(), window)
        self.assertGreater(expiry - timezone.now(), window - timedelta(minutes=1))
        self.assertEqual(self.client.get("/api/v1/staff/session/").json()["expires_at"], response.json()["expires_at"])
        self.assertEqual(self.client.post("/api/v1/staff/logout/").status_code, 200)

    def test_staff_can_upload_gallery_photo(self):
        staff = get_user_model().objects.create_user("gallery", password="secret", is_staff=True)
        self.client.force_authenticate(staff)
        image = BytesIO()
        Image.new("RGB", (4, 4), "white").save(image, format="PNG")
        with TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=directory):
            file = SimpleUploadedFile("photo.png", image.getvalue(), content_type="image/png")
            response = self.client.post(f"/api/v1/staff/products/{self.product.id}/upload-gallery/", {"images": [file]}, format="multipart")
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(len(response.data["gallery_urls"]), 1)

    def test_staff_can_remove_a_saved_product_photo(self):
        """A stored photograph can be taken back off a product.

        `image` is built from a model ImageField, which refuses both null and
        the empty string, so an uploaded primary photo could only ever be
        replaced by another file -- never removed.
        """
        staff = get_user_model().objects.create_user("photo", password="secret", is_staff=True)
        self.client.force_authenticate(staff)
        image = BytesIO()
        Image.new("RGB", (4, 4), "white").save(image, format="PNG")
        with TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=directory):
            upload = SimpleUploadedFile("primary.png", image.getvalue(), content_type="image/png")
            saved = self.client.patch(f"/api/v1/staff/products/{self.product.id}/",
                                      {"image": upload}, format="multipart")
            self.assertEqual(saved.status_code, 200, saved.data)
            self.product.refresh_from_db()
            self.assertTrue(self.product.image.name)

            cleared = self.client.patch(f"/api/v1/staff/products/{self.product.id}/",
                                        {"image": None, "image_url": "", "gallery_urls": []},
                                        format="json")
            self.assertEqual(cleared.status_code, 200, cleared.data)
            self.product.refresh_from_db()
            self.assertEqual(self.product.image.name, "")
            self.assertEqual(self.product.image_url, "")
            self.assertEqual(self.product.gallery_urls, [])

    def test_inventory_filters_and_adjustment_reasons(self):
        staff = get_user_model().objects.create_user("stock", password="secret", is_staff=True)
        self.client.force_authenticate(staff)
        self.assertEqual(self.client.get('/api/v1/staff/variants/?stock=low').data['count'], 1)
        self.assertEqual(self.client.get('/api/v1/staff/inventory-summary/').data['units_on_hand'], 3)
        self.assertEqual(self.client.get('/api/v1/staff/variants/?stock=out').data['count'], 0)
        self.assertEqual(self.client.get('/api/v1/staff/variants/?search=YV-LIN').data['count'], 1)
        self.assertEqual(self.client.get('/api/v1/staff/variants/?stock=wrong').status_code, 400)
        invalid = self.client.post(f'/api/v1/staff/variants/{self.variant.id}/adjust/', {'delta': -1, 'reason': 'received', 'note': 'Test'}, format='json')
        self.assertEqual(invalid.status_code, 400)
        valid = self.client.post(f'/api/v1/staff/variants/{self.variant.id}/adjust/', {'delta': 2, 'reason': 'received', 'note': 'Test receipt'}, format='json')
        self.assertEqual(valid.status_code, 200)
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.stock_on_hand, 5)
        self.assertEqual(self.client.get('/api/v1/staff/inventory-summary/').data['units_on_hand'], 5)

    def _bulk_setup(self, orders=3, paid=True):
        """A staff session and `orders` freshly placed manual-payment orders.

        Marked paid by default, standing in for staff recording the bank or UPI
        reference: nothing is fulfilled until the money is in, so a test about
        packing or shipping needs that step done first. Pass paid=False to
        exercise the unpaid path.
        """
        staff = get_user_model().objects.create_user("bulk_staff", password="secret", is_staff=True)
        self.client.force_authenticate(staff)
        self.variant.stock_on_hand = orders * 2
        self.variant.save(update_fields=["stock_on_hand"])
        placed = []
        for _ in range(orders):
            response = self.client.post("/api/v1/orders/", self.payload, format="json", HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
            self.assertEqual(response.status_code, 201, response.data)
            placed.append(Order.objects.get(number=response.data["number"]))
        if paid:
            Order.objects.filter(pk__in=[order.pk for order in placed]).update(
                payment_status=Order.PaymentStatus.PAID, paid_at=timezone.now())
            for order in placed:
                order.refresh_from_db()
        return placed

    def _advance(self, order, *steps, tracking=None):
        for step in steps:
            change_order_status(order.id, step, tracking_number=tracking)
        order.refresh_from_db()
        return order

    def test_bulk_transition_walks_stages_and_reports_skips(self):
        first, second, done = self._bulk_setup()
        self._advance(done, "confirmed", "processing", "packed")
        self._advance(done, "shipped", tracking="AWB1")
        self._advance(done, "delivered")

        response = self.client.post(
            "/api/v1/staff/orders/bulk-transition/",
            {"ids": [first.id, second.id, done.id], "status": "processing"},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual({row["number"] for row in response.data["updated"]}, {first.number, second.number})
        self.assertEqual([row["number"] for row in response.data["skipped"]], [done.number])
        # placed -> confirmed -> processing, walked in a single action
        first.refresh_from_db()
        self.assertEqual(first.status, Order.Status.PROCESSING)

        # "Fulfilled" means packed, which needs no tracking number.
        packed = self.client.post("/api/v1/staff/orders/bulk-transition/", {"ids": [first.id], "status": "packed"}, format="json")
        self.assertEqual(packed.data["updated"][0]["status"], "packed")

        # On hold, then resumed.
        held = self.client.post("/api/v1/staff/orders/bulk-transition/", {"ids": [second.id], "status": "on_hold"}, format="json")
        self.assertEqual(held.data["updated"][0]["status"], "on_hold")
        second.refresh_from_db()
        self.assertEqual(second.status, Order.Status.ON_HOLD)
        resumed = self.client.post("/api/v1/staff/orders/bulk-transition/", {"ids": [second.id], "status": "packed"}, format="json")
        self.assertEqual(resumed.data["updated"][0]["status"], "packed")

        # A held order cannot skip straight to shipped without being packed first.
        self.assertEqual(status_route(Order.Status.ON_HOLD, Order.Status.SHIPPED), [Order.Status.PACKED, Order.Status.SHIPPED])

        self.assertEqual(self.client.post("/api/v1/staff/orders/bulk-transition/", {"ids": [], "status": "packed"}, format="json").status_code, 400)
        self.assertEqual(self.client.post("/api/v1/staff/orders/bulk-transition/", {"ids": [first.id], "status": "nonsense"}, format="json").status_code, 400)

    def test_manual_payment_is_staff_only_and_needs_a_reference(self):
        order, = self._bulk_setup(orders=1, paid=False)
        url = f"/api/v1/staff/orders/{order.id}/record-manual-payment/"

        # A customer cannot choose manual at checkout while the owner has it off.
        # Use the remaining unit so stock validation does not mask the payment rule.
        StoreSettings.objects.filter(pk=1).update(manual_payment_enabled=False)
        self.variant.stock_on_hand += 1
        self.variant.save(update_fields=["stock_on_hand"])
        rejected = self.client.post("/api/v1/orders/", {**self.payload, "payment_method": "manual",
                                    "items": [{**self.payload["items"][0], "quantity": 1}]},
                                    format="json", HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        self.assertEqual(rejected.status_code, 400)

        # Staff must supply a reference.
        self.assertEqual(self.client.post(url, {"reference": "  "}, format="json").status_code, 400)

        recorded = self.client.post(url, {"reference": "NEFT/2026/0912"}, format="json")
        self.assertEqual(recorded.status_code, 200, recorded.data)
        order.refresh_from_db()
        self.assertEqual(order.payment_method, Order.PaymentMethod.MANUAL)
        self.assertEqual(order.payment_status, Order.PaymentStatus.PAID)
        self.assertEqual(order.manual_payment_reference, "NEFT/2026/0912")
        self.assertIsNotNone(order.paid_at)

        # The same money cannot be recorded twice.
        self.assertEqual(self.client.post(url, {"reference": "NEFT/2026/0912"}, format="json").status_code, 400)

        # Once paid it fulfils like any other order.
        moved = self.client.post("/api/v1/staff/orders/bulk-transition/", {"ids": [order.id], "status": "packed"}, format="json")
        self.assertEqual(moved.data["updated"][0]["status"], "packed")

    def test_manual_order_cannot_ship_before_payment_is_recorded(self):
        order, = self._bulk_setup(orders=1)
        # An order still awaiting an online payment is blocked from fulfilment.
        Order.objects.filter(pk=order.pk).update(payment_method=Order.PaymentMethod.MANUAL,
                                                 payment_status=Order.PaymentStatus.PENDING)
        blocked = self.client.post("/api/v1/staff/orders/bulk-transition/", {"ids": [order.id], "status": "packed"}, format="json")
        self.assertEqual(blocked.data["updated"], [])
        self.assertIn("Payment must be captured", blocked.data["skipped"][0]["reason"])
        # Bulk capture will not invent a reference for it.
        batch = self.client.post("/api/v1/staff/orders/bulk-capture/", {"ids": [order.id]}, format="json")
        self.assertEqual(batch.data["captured"], [])
        self.assertIn("reference", batch.data["skipped"][0]["reason"])
        # An unpaid manual order can still be cancelled without gateway reconciliation.
        cancelled = self.client.post(f"/api/v1/staff/orders/{order.id}/transition/", {"status": "cancelled"}, format="json")
        self.assertEqual(cancelled.status_code, 200, cancelled.data)

    def test_bulk_capture_never_invents_a_manual_payment(self):
        """Bulk capture is for online orders only.

        Cash on delivery used to be collectable in bulk once an order reached
        delivered. With it folded into manual payment there is nothing to bulk
        collect: money taken outside the store is recorded one order at a time,
        against its own bank, UPI or cash reference, so a reference is never
        invented for a batch.
        """
        unpaid, paid = self._bulk_setup(orders=2, paid=False)
        Order.objects.filter(pk=paid.pk).update(payment_status=Order.PaymentStatus.PAID)

        response = self.client.post("/api/v1/staff/orders/bulk-capture/",
                                    {"ids": [unpaid.id, paid.id]}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["captured"], [])
        reasons = {row["number"]: row["reason"] for row in response.data["skipped"]}
        self.assertIn("reference", reasons[unpaid.number])
        self.assertEqual(reasons[paid.number], "Already paid.")
        unpaid.refresh_from_db()
        self.assertEqual(unpaid.payment_status, Order.PaymentStatus.PENDING)
        self.assertIsNone(unpaid.paid_at)

    def test_bulk_invoices_render_every_selected_order(self):
        first, second = self._bulk_setup(orders=2)
        response = self.client.get(f"/api/v1/staff/orders/invoices/?ids={first.id},{second.id}")
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn(first.number, body)
        self.assertIn(second.number, body)
        self.assertIn("not a GST tax invoice", body)
        self.assertEqual(self.client.get("/api/v1/staff/orders/invoices/?ids=").status_code, 400)

    def test_order_work_views_archive_and_internal_note(self):
        # Unpaid on purpose: this covers the "unpaid" work view.
        first, second = self._bulk_setup(orders=2, paid=False)
        base = "/api/v1/staff/orders/"
        self.assertEqual(self.client.get(base + "?view=unfulfilled").data["count"], 2)
        archived = self.client.post(f"{base}{first.id}/archive/", {"archived": True}, format="json")
        self.assertEqual(archived.status_code, 200, archived.data)
        self.assertIsNotNone(archived.data["archived_at"])
        self.assertEqual([row["id"] for row in self.client.get(base + "?view=archived").data["results"]], [first.id])
        self.assertEqual([row["id"] for row in self.client.get(base + "?view=unfulfilled").data["results"]], [second.id])
        note = self.client.post(f"{base}{first.id}/note/", {"note": "Pack the fragile nozzle separately."}, format="json")
        self.assertEqual(note.status_code, 200, note.data)
        self.assertEqual(note.data["staff_note"], "Pack the fragile nozzle separately.")
        self.assertEqual(self.client.get(base + "?view=unknown").status_code, 400)
        self.assertEqual(self.client.post(f"{base}{first.id}/archive/", {"archived": False}, format="json").status_code, 200)
        self.assertEqual(self.client.get(base + "?view=archived").data["count"], 0)
        second.status = Order.Status.CANCELLED
        second.save(update_fields=["status"])
        self.assertEqual([row["id"] for row in self.client.get(base + "?view=unpaid").data["results"]], [first.id])
        self.assertEqual([row["id"] for row in self.client.get(base + "?payment=pending").data["results"]], [first.id])
        self.assertEqual(self.client.get("/api/v1/staff/payment-summary/").data["breakdown"]["pending"]["count"], 1)
        self.assertEqual(self.client.get("/api/v1/staff/dashboard/").data["unpaid_orders"], 1)

    def test_inventory_rows_carry_category_and_filter_by_it(self):
        staff = get_user_model().objects.create_user("inventory_staff", password="secret", is_staff=True)
        self.client.force_authenticate(staff)
        trousers = Product.objects.create(slug="wide-trousers", name="Wide Trousers", category="Trousers", brand="Yuvii", status="active")
        Variant.objects.create(product=trousers, sku="YV-TRO-M", option_one="M", option_two="Olive", price_paise=129900, stock_on_hand=4)

        rows = self.client.get("/api/v1/staff/variants/").data["results"]
        self.assertEqual({row["sku"]: row["category"] for row in rows},
                         {"YV-LIN-M": "Shirts", "YV-TRO-M": "Trousers"})

        # The product list filters by category too.
        products = self.client.get("/api/v1/staff/products/?category=trousers")
        self.assertEqual([row["slug"] for row in products.data["results"]], ["wide-trousers"])
        self.assertEqual(self.client.get("/api/v1/staff/products/?category=nothing").data["count"], 0)

        only = self.client.get("/api/v1/staff/variants/?category=trousers")
        self.assertEqual([row["sku"] for row in only.data["results"]], ["YV-TRO-M"])
        # Category also matches the search box.
        found = self.client.get("/api/v1/staff/variants/?search=shirt")
        self.assertIn("YV-LIN-M", [row["sku"] for row in found.data["results"]])
        self.assertEqual(self.client.get("/api/v1/staff/variants/?category=nothing").data["results"], [])

    def _staff_with(self, username, permissions, role="custom"):
        person = get_user_model().objects.create_user(username, password="secret", is_staff=True)
        StaffProfile.objects.create(user=person, role=role, permissions=permissions)
        return person

    def test_permissions_are_enforced_not_just_displayed(self):
        order, = self._bulk_setup(orders=1)
        looker = self._staff_with("looker", ROLES["read_only"][2], role="read_only")
        self.client.force_authenticate(looker)

        # Read only can look at orders...
        self.assertEqual(self.client.get("/api/v1/staff/orders/").status_code, 200)
        # ...but cannot move, capture, refund or print them.
        self.assertEqual(self.client.post(f"/api/v1/staff/orders/{order.id}/transition/",
                                          {"status": "confirmed"}, format="json").status_code, 403)
        self.assertEqual(self.client.post("/api/v1/staff/orders/bulk-transition/",
                                          {"ids": [order.id], "status": "packed"}, format="json").status_code, 403)
        self.assertEqual(self.client.post("/api/v1/staff/orders/bulk-capture/",
                                          {"ids": [order.id]}, format="json").status_code, 403)
        self.assertEqual(self.client.get(f"/api/v1/staff/orders/invoices/?ids={order.id}").status_code, 403)
        # Nor edit the catalogue, see money, or reach staff administration.
        self.assertEqual(self.client.post("/api/v1/staff/products/", {"name": "X"}, format="json").status_code, 403)
        self.assertEqual(self.client.get("/api/v1/staff/payment-summary/").status_code, 403)
        self.assertEqual(self.client.get("/api/v1/staff/members/").status_code, 403)
        self.assertEqual(self.client.get("/api/v1/staff/permissions/").status_code, 403)
        # The session tells the admin exactly what to show.
        self.client.logout()
        self.client.force_authenticate(looker)
        self.assertEqual(self.client.get("/api/v1/staff/orders/").status_code, 200)

    def test_fulfilment_staff_can_pack_but_not_touch_money(self):
        order, = self._bulk_setup(orders=1)
        packer = self._staff_with("packer", ROLES["fulfilment"][2], role="fulfilment")
        self.client.force_authenticate(packer)
        moved = self.client.post("/api/v1/staff/orders/bulk-transition/",
                                 {"ids": [order.id], "status": "packed"}, format="json")
        self.assertEqual(moved.status_code, 200, moved.data)
        self.assertEqual(moved.data["updated"][0]["status"], "packed")
        self.assertEqual(self.client.post(f"/api/v1/staff/orders/{order.id}/record-manual-payment/",
                                          {"reference": "X"}, format="json").status_code, 403)
        self.assertEqual(self.client.get("/api/v1/staff/return-summary/").status_code, 403)

    def test_delivery_rates_are_granted_apart_from_store_settings(self):
        rates_only = self._staff_with("rates", ["shipping.rates"])
        self.client.force_authenticate(rates_only)
        # Reading settings is allowed, because the home state still lives there.
        self.assertEqual(self.client.get("/api/v1/staff/settings/").status_code, 200)
        allowed = self.client.patch("/api/v1/staff/settings/", {"home_state": "Kerala"}, format="json")
        self.assertEqual(allowed.status_code, 200, allowed.data)
        self.assertEqual(StoreSettings.current().home_state, "Kerala")
        # Anything beyond that needs the settings permission.
        refused = self.client.patch("/api/v1/staff/settings/", {"checkout_enabled": False}, format="json")
        self.assertEqual(refused.status_code, 403)
        self.assertTrue(StoreSettings.current().checkout_enabled)
    def test_owner_keeps_everything_and_nobody_edits_their_own_access(self):
        owner = get_user_model().objects.create_superuser("owner", password="secret")
        manager = self._staff_with("manager", ROLES["manager"][2], role="manager")
        self.client.force_authenticate(owner)

        rows = {row["username"]: row for row in self.client.get("/api/v1/staff/members/").data}
        self.assertTrue(rows["owner"]["is_owner"])
        self.assertEqual(set(rows["owner"]["permissions"]), set(ALL_PERMISSIONS))
        self.assertNotIn("staff.manage", rows["manager"]["permissions"])

        # The owner cannot be demoted, and nobody can widen their own access.
        self.assertEqual(self.client.patch(f"/api/v1/staff/members/{owner.id}/",
                                           {"role": "read_only"}, format="json").status_code, 400)
        granted = self.client.patch(f"/api/v1/staff/members/{manager.id}/",
                                    {"role": "custom", "permissions": ["orders.view", "orders.refund"]}, format="json")
        self.assertEqual(granted.status_code, 200, granted.data)
        self.assertEqual(granted.data["permissions"], sorted(["orders.view", "orders.refund"]))
        self.assertEqual(self.client.patch(f"/api/v1/staff/members/{manager.id}/",
                                           {"permissions": ["orders.view", "not.a.permission"]}, format="json").status_code, 400)

        self.client.force_authenticate(manager)
        self.assertEqual(self.client.patch(f"/api/v1/staff/members/{manager.id}/",
                                           {"role": "owner"}, format="json").status_code, 403)

    def test_image_upload_accepts_a_browsed_file_and_refuses_junk(self):
        import io as _io
        from PIL import Image as _Image
        from django.core.files.uploadedfile import SimpleUploadedFile

        staff = self._staff_with("uploader", ["products.edit"])
        self.client.force_authenticate(staff)
        buffer = _io.BytesIO()
        _Image.new("RGB", (8, 8), "white").save(buffer, format="PNG")
        photo = SimpleUploadedFile("shirt.png", buffer.getvalue(), content_type="image/png")

        response = self.client.post("/api/v1/staff/uploads/", {"image": photo, "folder": "products"}, format="multipart")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertTrue(response.data["url"].endswith(".png"))
        self.assertIn("products/", response.data["url"])

        # A renamed non-image is rejected rather than stored.
        fake = SimpleUploadedFile("evil.png", b"this is not an image", content_type="image/png")
        bad = self.client.post("/api/v1/staff/uploads/", {"image": fake, "folder": "products"}, format="multipart")
        self.assertEqual(bad.status_code, 400)
        # Folders are restricted, so an upload cannot be written anywhere it likes.
        buffer.seek(0)
        stray = SimpleUploadedFile("x.png", buffer.getvalue(), content_type="image/png")
        self.assertEqual(self.client.post("/api/v1/staff/uploads/", {"image": stray, "folder": "../secrets"},
                                          format="multipart").status_code, 400)

        # Someone with no editing permission cannot upload at all.
        looker = self._staff_with("looker_upload", ["orders.view"])
        self.client.force_authenticate(looker)
        buffer.seek(0)
        denied = SimpleUploadedFile("y.png", buffer.getvalue(), content_type="image/png")
        self.assertEqual(self.client.post("/api/v1/staff/uploads/", {"image": denied, "folder": "products"},
                                          format="multipart").status_code, 403)

    def test_order_still_requires_a_pincode(self):
        # The bag prices without one, but a parcel cannot be addressed without it.
        response = self.client.post("/api/v1/checkout/quote/", {
            "items": [{"productId": "linen-shirt", "option": "M", "quantity": 1}], "state": "Tamil Nadu",
        }, format="json")
        self.assertEqual(response.status_code, 200, response.data)

        response = self.client.post("/api/v1/orders/", {
            "items": [{"productId": "linen-shirt", "option": "M", "quantity": 1}],
            "name": "A Shopper", "phone": "9876543210", "address": "1 Example Road",
            "city": "Chennai", "state": "Tamil Nadu", "payment_method": "manual",
        }, format="json", HTTP_IDEMPOTENCY_KEY="no-pincode-key")
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("pincode", response.data)

    def test_an_order_needs_a_signed_in_customer(self):
        """Buying without signing in is refused, and refused before validation.

        The whole point of the change: an anonymous caller must not be able to
        place an order, and must not learn anything about the payload either.
        """
        self._sign_out()
        response = self.client.post("/api/v1/orders/", self.payload, format="json",
                                    HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        self.assertEqual(response.status_code, 401)
        self.assertEqual(Order.objects.count(), 0)
        # A malformed payload gets the same answer, so nothing is leaked by probing.
        broken = self.client.post("/api/v1/orders/", {"items": []}, format="json",
                                  HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        self.assertEqual(broken.status_code, 401)

    def _sign_in(self, uid="uid-asha", email="asha@example.com", name="Asha"):
        """A signed-in customer, without reaching Firebase.

        Only the token check is stubbed. Everything after it -- the Customer row,
        the session, the order -- runs for real.
        """
        # get_or_create so a test may sign in again after force_authenticate(None)
        # without colliding with the customer setUp already made.
        customer, _ = Customer.objects.get_or_create(
            firebase_uid=uid, defaults={"email": email, "name": name})
        session = self.client.session
        session[CUSTOMER_SESSION_KEY] = customer.pk
        session.save()
        return customer

    def _sign_out(self):
        session = self.client.session
        session.pop(CUSTOMER_SESSION_KEY, None)
        session.save()

    def test_a_signed_in_customer_can_order_and_is_recorded_on_it(self):
        customer = self.customer
        response = self.client.post("/api/v1/orders/", self.payload, format="json",
                                    HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        self.assertEqual(response.status_code, 201, response.data)
        order = Order.objects.get()
        self.assertEqual(order.customer_id, customer.pk)
        # Copied onto the order, not read through the relation, so changing the
        # Google address later cannot rewrite where this receipt was sent.
        self.assertEqual(order.email, "asha@example.com")
        # The number is remembered for the next checkout.
        customer.refresh_from_db()
        self.assertEqual(customer.mobile, self.payload["phone"])

    def test_order_emails_are_queued_beside_whatsapp(self):
        """The two channels are independent, on one queue."""
        self.client.post("/api/v1/orders/", self.payload, format="json",
                         HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        order = Order.objects.get()
        channels = set(order.notifications.filter(event_type="order_placed").values_list("channel", flat=True))
        self.assertEqual(channels, {"whatsapp", "email"})

        # Declining WhatsApp still leaves the email, and vice versa.
        Order.objects.filter(pk=order.pk).update(whatsapp_opt_in=False)
        order.refresh_from_db()
        order.notifications.all().delete()
        queue_notification(order, "order_shipped")
        self.assertEqual(
            set(order.notifications.values_list("channel", flat=True)), {"email"})

    def test_each_notification_worker_only_takes_its_own_channel(self):
        """An email event must never be handed to the WhatsApp sender.

        The WhatsApp worker filtered on status alone, so adding a second channel
        to the same outbox would have had it trying to send emails over Meta.
        """
        self.client.post("/api/v1/orders/", self.payload, format="json",
                         HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        order = Order.objects.get()
        self.assertEqual(order.notifications.count(), 2)
        whatsapp = NotificationEvent.objects.filter(status="pending", channel="whatsapp", order__whatsapp_opt_in=True)
        email = NotificationEvent.objects.filter(status="pending", channel="email").exclude(order__email="")
        self.assertEqual(list(whatsapp.values_list("channel", flat=True)), ["whatsapp"])
        self.assertEqual(list(email.values_list("channel", flat=True)), ["email"])

    def test_existing_orders_without_a_customer_are_left_alone(self):
        """The orders placed before sign-in existed keep working.

        They stay in the admin and remain findable by number and mobile; they are
        not claimed by whoever signs in with a matching number.
        """
        legacy = Order.objects.create(
            idempotency_key=uuid.uuid4(), request_hash="x", guest_name="Old Buyer",
            mobile="9998887777", street_address="1 Old Road", city="Chennai",
            state="Tamil Nadu", pincode="600001", payment_method="manual",
            subtotal_paise=1000, discount_paise=0, shipping_paise=0, total_paise=1000)
        self.assertIsNone(legacy.customer_id)
        self.client.post("/api/v1/orders/", {**self.payload, "phone": "9998887777"},
                         format="json", HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        legacy.refresh_from_db()
        self.assertIsNone(legacy.customer_id)
        self.assertTrue(Order.objects.filter(number=legacy.number, customer__isnull=True).exists())

    def test_account_history_shows_only_your_own_orders(self):
        """The history is scoped to the account, not to a reused phone number.

        Matching on mobile or email would hand somebody another person's order
        the moment a number was recycled, so this pins the scoping.
        """
        self.client.post("/api/v1/orders/", self.payload, format="json",
                         HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        mine = self.client.get("/api/v1/account/orders/")
        self.assertEqual(mine.status_code, 200)
        self.assertEqual(len(mine.data), 1)
        self.assertEqual(mine.data[0]["number"], Order.objects.get().number)

        # A different account, ordering to the very same mobile number, must not
        # see the first customer's order.
        self._sign_in(uid="uid-other", email="other@example.com", name="Other")
        theirs = self.client.get("/api/v1/account/orders/")
        self.assertEqual(theirs.status_code, 200)
        self.assertEqual(theirs.data, [])

        # And signed out, there is no history at all.
        self._sign_out()
        self.assertEqual(self.client.get("/api/v1/account/orders/").status_code, 401)

    def test_account_history_never_carries_staff_only_detail(self):
        """A customer sees their order, not the shop's notes about it."""
        self.client.post("/api/v1/orders/", self.payload, format="json",
                         HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        Order.objects.update(staff_note="Ring the bell twice")
        row = self.client.get("/api/v1/account/orders/").data[0]
        for leaked in ("staff_note", "idempotency_key", "request_hash", "email",
                       "razorpay_order_id", "razorpay_payment_id", "mobile"):
            self.assertNotIn(leaked, row)

    def test_scheduled_discount_and_staff_preview(self):
        # Scoped to a product. It used to be scoped to a collection, which the
        # store no longer has; what this test covers is the schedule and preview.
        future = Coupon.objects.create(code="LATER20", kind="percent", value=20, starts_at=timezone.now()+timedelta(days=1))
        future.products.add(self.product)
        cart = {"items": [{"productId": "linen-shirt", "option": "M", "quantity": 1}], "pincode": "600001", "coupon_code": "LATER20"}
        self.assertEqual(self.client.post("/api/v1/checkout/quote/", cart, format="json").status_code, 400)
        future.starts_at = timezone.now()-timedelta(minutes=1)
        future.save(update_fields=["starts_at"])
        user = get_user_model().objects.create_user("discount_manager", password="secret", is_staff=True)
        self.client.force_authenticate(user)
        preview = self.client.post(f"/api/v1/staff/coupons/{future.id}/preview/", {"items": cart["items"], "pincode": "600001"}, format="json")
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertEqual(preview.data["discount_paise"], 29980)

    def test_staff_reporting_and_order_fulfilment(self):
        response = self.client.post("/api/v1/orders/", self.payload, format="json", HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        self.assertEqual(response.status_code, 201)
        user = get_user_model().objects.create_user("manager", password="secret", is_staff=True)
        self.client.force_authenticate(user)
        payments = self.client.get("/api/v1/staff/payment-summary/")
        self.assertEqual(payments.status_code, 200)
        self.assertEqual(payments.data["breakdown"]["pending"]["count"], 1)
        self.assertNotIn("key_secret", payments.data["razorpay"])
        self.assertEqual(self.client.get('/api/v1/staff/products/?search=YV-LIN-M').data['count'], 1)
        self.assertEqual(self.client.get('/api/v1/staff/products/?category=Shirts&status=active').data['count'], 1)
        self.assertEqual(self.client.get('/api/v1/staff/products/?category=Invalid').data['count'], 0)
        dashboard = self.client.get("/api/v1/staff/dashboard/")
        self.assertEqual(dashboard.status_code, 200)
        self.assertEqual(dashboard.data["total_orders"], 1)
        self.assertEqual(dashboard.data["total_customers"], 1)
        self.assertEqual(dashboard.data["unpaid_orders"], 1)
        self.assertEqual(dashboard.data["return_requests"], 0)
        order = Order.objects.first()
        self.assertEqual(self.client.get('/api/v1/staff/orders/?status=open').data['count'], 1)
        self.assertEqual(self.client.get('/api/v1/staff/orders/?search=600001').data['count'], 1)
        self.assertEqual(self.client.get('/api/v1/staff/orders/?status=delivered').data['count'], 0)
        self.assertEqual(self.client.get('/api/v1/staff/orders/?status=invalid').status_code, 400)
        # Nothing moves until the money is in: staff record the reference first.
        self.assertEqual(self.client.post(f"/api/v1/staff/orders/{order.id}/record-manual-payment/",
                                          {"reference": "NEFT/2026/5521"}, format="json").status_code, 200)
        for target in ["confirmed", "processing", "packed"]:
            result = self.client.post(f"/api/v1/staff/orders/{order.id}/transition/", {"status": target}, format="json")
            self.assertEqual(result.status_code, 200, result.data)
        shipped = self.client.post(f"/api/v1/staff/orders/{order.id}/transition/", {"status": "shipped", "tracking_number": "SHIP123"}, format="json")
        self.assertEqual(shipped.status_code, 200, shipped.data)
        delivered = self.client.post(f"/api/v1/staff/orders/{order.id}/transition/", {"status": "delivered"}, format="json")
        self.assertEqual(delivered.status_code, 200, delivered.data)
        payments = self.client.get("/api/v1/staff/payment-summary/")
        self.assertEqual(payments.data["breakdown"]["paid"]["count"], 1)
        summary = self.client.get(f"/api/v1/staff/orders/{order.id}/invoice/")
        self.assertEqual(summary.status_code, 200)
        self.assertContains(summary, "not a GST tax invoice")
        dashboard = self.client.get("/api/v1/staff/dashboard/")
        self.assertEqual(dashboard.data["total_sales_paise"], 309700)
        self.assertEqual(dashboard.data["unpaid_orders"], 0)
        self.assertEqual(dashboard.data["previous_sales_paise"], 0)
        self.assertEqual(len(dashboard.data["revenue_chart"]), 30)
        # The Orders, Customers and Products cards each plot a daily series.
        activity = dashboard.data["activity_chart"]
        self.assertEqual(len(activity), 30)
        self.assertEqual(sorted(activity[0].keys()), ["customers", "day", "orders", "products"])
        today = timezone.localdate().isoformat()
        placed_today = next(row for row in activity if row["day"] == today)
        self.assertEqual(placed_today["orders"], Order.objects.filter(created_at__date=today).count())
        # Two orders from the same mobile count as one customer for the day.
        self.assertEqual(placed_today["customers"], Order.objects.filter(created_at__date=today).values("mobile").distinct().count())
        self.assertEqual(sum(row["products"] for row in activity), Product.objects.count())
        self.assertEqual(self.client.get("/api/v1/staff/dashboard/?days=7").data["period"]["days"], 7)
        self.assertEqual(self.client.get("/api/v1/staff/dashboard/?days=8").status_code, 400)

    def test_weight_rates_price_their_own_category(self):
        """Filament is bought by the kilogram, so its delivery is priced by weight.

        Pins the two rules that decide what a customer is charged: a weight rate
        is fed by its own category's weight, not the whole cart, and a weight no
        rate covers falls back to the zone's flat rate instead of shipping free.
        """
        filament = Category.objects.create(name="Filament", slug="filament")
        spool = Product.objects.create(slug="pla-black", name="PLA Black", category="Filament",
                                       category_ref=filament, status="active")
        Variant.objects.create(product=spool, sku="TX-PLA-BLK", price_paise=129900,
                               stock_on_hand=20, weight_grams=1000)
        ShippingRate.objects.create(zone=self.zone, name="Filament to 2kg",
                                    kind=ShippingRate.Kind.WEIGHT, category=filament,
                                    min_grams=0, max_grams=2000, amount_paise=5900)
        ShippingRate.objects.create(zone=self.zone, name="Filament 2-6kg",
                                    kind=ShippingRate.Kind.WEIGHT, category=filament,
                                    min_grams=2000, max_grams=6000, amount_paise=11900)

        def ship(quantity):
            response = self.client.post("/api/v1/checkout/quote/", {
                "items": [{"productId": "pla-black", "option": "TX-PLA-BLK", "quantity": quantity}],
                "pincode": "110001", "state": "Delhi",
            }, format="json")
            self.assertEqual(response.status_code, 200, response.data)
            return response.data["shipping_paise"]

        # 1 kg: the first band, which is dearer than nothing and cheaper than flat.
        self.assertEqual(ship(1), 9900)   # flat 9900 is dearest and carries the parcel
        # 2 kg: the boundary is exclusive below, so the second band takes it and
        # is dearer than the flat rate.
        self.assertEqual(ship(2), 11900)
        self.assertEqual(ship(5), 11900)
        # 7 kg is past every band, so only the zone's flat rate is left.
        self.assertEqual(ship(7), 9900)

    def test_weight_priced_category_does_not_drag_in_the_rest_of_the_cart(self):
        """A spool is weighed on its own lines, not on the whole basket."""
        filament = Category.objects.create(name="Filament", slug="filament")
        spool = Product.objects.create(slug="pla-white", name="PLA White", category="Filament",
                                       category_ref=filament, status="active")
        Variant.objects.create(product=spool, sku="TX-PLA-WHT", price_paise=129900,
                               stock_on_hand=20, weight_grams=1000)
        # Dear enough to prove the band was chosen on the spool's own kilogram
        # rather than on the basket's total weight.
        ShippingRate.objects.create(zone=self.zone, name="Filament to 2kg",
                                    kind=ShippingRate.Kind.WEIGHT, category=filament,
                                    min_grams=0, max_grams=2000, amount_paise=14900)
        ShippingRate.objects.create(zone=self.zone, name="Filament over 2kg",
                                    kind=ShippingRate.Kind.WEIGHT, category=filament,
                                    min_grams=2000, max_grams=None, amount_paise=29900)
        response = self.client.post("/api/v1/checkout/quote/", {
            "items": [{"productId": "pla-white", "option": "TX-PLA-WHT", "quantity": 1},
                      {"productId": "linen-shirt", "option": "M", "quantity": 1}],
            "pincode": "110001", "state": "Delhi",
        }, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        # The shirt weighs nothing, so the spool is still in the first band.
        self.assertEqual(response.data["shipping_paise"], 14900)

    def test_a_rate_window_cannot_be_inverted(self):
        """An upper bound below its lower bound would describe no cart at all."""
        staff = get_user_model().objects.create_user("rates_staff", password="secret", is_staff=True, is_superuser=True)
        self.client.force_authenticate(staff)

        def post(**extra):
            body = {"zone": self.zone.id, "name": "Band", "kind": "weight", "amount_paise": 5900}
            body.update(extra)
            return self.client.post("/api/v1/staff/shipping-rates/", body, format="json")

        self.assertEqual(post(min_grams=5000, max_grams=4000).status_code, 400)
        self.assertEqual(post(min_order_paise=5000, max_order_paise=4000).status_code, 400)
        self.assertEqual(post(min_delivery_days=5, max_delivery_days=2).status_code, 400)
        # A free rate that also charges is a contradiction worth refusing.
        self.assertEqual(post(kind="free", amount_paise=5900).status_code, 400)
        # Bands that meet end to end are fine, and "and over" closes the table.
        self.assertEqual(post(name="To 2kg", min_grams=0, max_grams=2000).status_code, 201)
        self.assertEqual(post(name="Over 2kg", min_grams=2000, max_grams=None).status_code, 201)

    def test_shipping_rate_follows_the_zone_the_address_falls_in(self):
        """A named state beats the fallback, however the shopper spells it."""
        ShippingZone.objects.create(profile=self.profile, name="Tamil Nadu", states=["Tamil Nadu"])
        home = ShippingZone.objects.get(profile=self.profile, name="Tamil Nadu")
        ShippingRate.objects.create(zone=home, name="Local", kind=ShippingRate.Kind.FLAT,
                                    amount_paise=4900)
        items = [{"productId": "linen-shirt", "option": "M", "quantity": 1}]

        def shipping(state):
            response = self.client.post("/api/v1/checkout/quote/",
                                        {"items": items, "state": state}, format="json")
            self.assertEqual(response.status_code, 200, response.data)
            return response.data["shipping_paise"]

        self.assertEqual(shipping("Tamil Nadu"), 4900)
        self.assertEqual(shipping("tamilnadu"), 4900)
        self.assertEqual(shipping("TAMIL  NADU"), 4900)
        # Everywhere the zone does not name falls to the catch-all.
        self.assertEqual(shipping("Kerala"), 9900)
        # A quote taken before the state is chosen must not under-charge.
        self.assertEqual(shipping(""), 9900)

    def test_a_zone_with_no_rate_cannot_be_delivered_to(self):
        """No rate means no price set, which is refused rather than shipped free."""
        self.rate.delete()
        quoted = self.client.post("/api/v1/checkout/quote/",
                                  {"items": self.payload["items"], "state": "Kerala"}, format="json")
        self.assertEqual(quoted.status_code, 200, quoted.data)
        self.assertFalse(quoted.data["deliverable"])
        self.assertEqual(quoted.data["shipping_paise"], 0)
        refused = self.client.post("/api/v1/orders/", self.payload, format="json",
                                   HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        self.assertEqual(refused.status_code, 400)
        self.assertEqual(Order.objects.count(), 0)

    def test_a_pincode_override_replaces_whatever_the_zone_charged(self):
        PincodeServiceability.objects.create(pincode="600001", shipping_fee_override_paise=0)
        free = self.client.post("/api/v1/checkout/quote/", {"items": self.payload["items"],
                                "pincode": "600001", "state": "Tamil Nadu"}, format="json")
        self.assertEqual(free.data["shipping_paise"], 0)
        self.assertTrue(free.data["deliverable"])

    def test_an_unserviceable_pincode_cannot_be_ordered_to(self):
        PincodeServiceability.objects.create(pincode="600001", delivery_available=False)
        quoted = self.client.post("/api/v1/checkout/quote/", {"items": self.payload["items"],
                                  "pincode": "600001", "state": "Tamil Nadu"}, format="json")
        self.assertFalse(quoted.data["deliverable"])
        refused = self.client.post("/api/v1/orders/", self.payload, format="json",
                                   HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        self.assertEqual(refused.status_code, 400)


class ShippingZoneTests(TestCase):
    """Stage 1: profiles, zones and pincode serviceability."""

    def setUp(self):
        self.client = APIClient()
        self.profile = ShippingProfile.objects.get(is_default=True)
        self.staff = get_user_model().objects.create_user("ship", password="secret", is_staff=True)
        StaffProfile.objects.update_or_create(
            user=self.staff, defaults={"role": "owner", "permissions": ALL_PERMISSIONS},
        )

    def sign_in(self):
        self.client.force_authenticate(self.staff)

    # ---- the default profile ----

    def test_migration_leaves_exactly_one_default_profile(self):
        self.assertEqual(ShippingProfile.objects.filter(is_default=True).count(), 1)

    def test_default_profile_cannot_be_deleted_or_deactivated(self):
        self.sign_in()
        removed = self.client.delete(f"/api/v1/staff/shipping-profiles/{self.profile.id}/")
        self.assertEqual(removed.status_code, 400)
        self.assertTrue(ShippingProfile.objects.filter(pk=self.profile.pk).exists())

        off = self.client.patch(f"/api/v1/staff/shipping-profiles/{self.profile.id}/",
                                {"is_active": False}, format="json")
        self.assertEqual(off.status_code, 400)

    def test_profile_crud(self):
        self.sign_in()
        made = self.client.post("/api/v1/staff/shipping-profiles/",
                                {"name": "  Bulky items  ", "description": "Printers"}, format="json")
        self.assertEqual(made.status_code, 201, made.data)
        self.assertEqual(made.data["name"], "Bulky items")
        self.assertFalse(made.data["is_default"])

        edited = self.client.patch(f"/api/v1/staff/shipping-profiles/{made.data['id']}/",
                                   {"description": "Printers and resin"}, format="json")
        self.assertEqual(edited.status_code, 200)
        self.assertEqual(self.client.delete(
            f"/api/v1/staff/shipping-profiles/{made.data['id']}/").status_code, 204)

    # ---- zones ----

    def zone(self, **overrides):
        body = {"profile": self.profile.id, "name": "South", "states": ["Tamil Nadu"]}
        body.update(overrides)
        return self.client.post("/api/v1/staff/shipping-zones/", body, format="json")

    def test_zone_needs_somewhere_to_reach(self):
        self.sign_in()
        empty = self.zone(states=[], pincodes=[])
        self.assertEqual(empty.status_code, 400)
        self.assertIn("states", empty.data)

    def test_zone_refuses_a_state_another_zone_in_the_profile_already_claims(self):
        """Two prices for one address, with no rule to choose between them."""
        self.sign_in()
        self.assertEqual(self.zone().status_code, 201)
        # Written differently on purpose: the clash is on the folded name.
        clash = self.zone(name="South again", states=["tamilnadu"])
        self.assertEqual(clash.status_code, 400)
        self.assertIn("already in the South zone", str(clash.data["states"]))

    def test_zone_refuses_a_repeated_pincode_within_the_profile(self):
        self.sign_in()
        self.assertEqual(self.zone(pincodes=["600001"]).status_code, 201)
        clash = self.zone(name="Islands", states=[], pincodes=["600001"])
        self.assertEqual(clash.status_code, 400)
        self.assertIn("600001", str(clash.data["pincodes"]))

    def test_the_same_state_may_sit_in_two_different_profiles(self):
        """Profiles govern different products, so they do not collide."""
        self.sign_in()
        self.assertEqual(self.zone().status_code, 201)
        other = ShippingProfile.objects.create(name="Bulky")
        self.assertEqual(self.zone(profile=other.id, name="South bulky").status_code, 201)

    def test_zone_rejects_a_malformed_pincode_and_a_repeat_in_its_own_list(self):
        self.sign_in()
        bad = self.zone(pincodes=["12345"])
        self.assertEqual(bad.status_code, 400)
        twice = self.zone(name="Twice", pincodes=["600001", "600001"])
        self.assertEqual(twice.status_code, 400)

    def test_zone_covers_reads_pincode_before_state(self):
        zone = ShippingZone.objects.create(
            profile=self.profile, name="South", states=["Tamil Nadu"], pincodes=["744101"],
        )
        self.assertTrue(zone.covers("TAMIL NADU"))
        self.assertTrue(zone.covers("tamilnadu"))
        self.assertTrue(zone.covers("Andaman and Nicobar Islands", "744101"))
        self.assertFalse(zone.covers("Kerala"))
        self.assertFalse(zone.covers(""))

    # ---- pincode serviceability ----

    def test_unlisted_pincode_is_serviceable(self):
        """The table holds exceptions, not a whitelist."""
        answer = self.client.get("/api/v1/shipping/serviceability/?pincode=600001")
        self.assertEqual(answer.status_code, 200)
        self.assertTrue(answer.data["serviceable"])

    def test_listed_pincode_reports_what_the_shop_set(self):
        PincodeServiceability.objects.create(
            pincode="682001", city="Kochi", state="Kerala", estimated_days=4,
        )
        answer = self.client.get("/api/v1/shipping/serviceability/?pincode=682001")
        self.assertEqual(answer.data["city"], "Kochi")
        self.assertEqual(answer.data["estimated_days"], 4)
        self.assertTrue(answer.data["serviceable"])

    def test_pincode_switched_off_is_refused_with_its_note(self):
        PincodeServiceability.objects.create(
            pincode="744101", delivery_available=False, note="Islands are not served.",
        )
        answer = self.client.get("/api/v1/shipping/serviceability/?pincode=744101")
        self.assertFalse(answer.data["serviceable"])
        self.assertEqual(answer.data["detail"], "Islands are not served.")
        self.assertIsNone(answer.data["estimated_days"])

    def test_serviceability_refuses_a_malformed_pincode(self):
        for value in ("", "12345", "abcdef", "1234567"):
            answer = self.client.get(f"/api/v1/shipping/serviceability/?pincode={value}")
            self.assertEqual(answer.status_code, 400)
            self.assertFalse(answer.data["valid"])

    def test_serviceability_keeps_the_shops_own_workings_private(self):
        """A shopper sees delivery, not how the table is organised."""
        zone = ShippingZone.objects.create(profile=self.profile, name="South", states=["Kerala"])
        PincodeServiceability.objects.create(
            pincode="682001", zone=zone, shipping_fee_override_paise=9900, note="Internal note",
        )
        answer = self.client.get("/api/v1/shipping/serviceability/?pincode=682001")
        body = json.dumps(answer.data)
        for leak in ("zone", "9900", "override", "Internal note"):
            self.assertNotIn(leak, body)

    # ---- CSV import ----

    def csv_upload(self, text, name="pins.csv"):
        return self.client.post(
            "/api/v1/staff/pincodes/bulk-import/",
            {"file": SimpleUploadedFile(name, text.encode("utf-8"), content_type="text/csv")},
            format="multipart",
        )

    def test_bulk_import_creates_then_updates(self):
        self.sign_in()
        first = self.csv_upload(
            "pincode,city,state,estimated_days\n600001,Chennai,Tamil Nadu,2\n682001,Kochi,Kerala,4\n"
        )
        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual((first.data["created"], first.data["updated"]), (2, 0))

        again = self.csv_upload("pincode,city,state\n600001,Chennai GPO,Tamil Nadu\n")
        self.assertEqual((again.data["created"], again.data["updated"]), (0, 1))
        self.assertEqual(PincodeServiceability.objects.get(pincode="600001").city, "Chennai GPO")
        self.assertEqual(PincodeServiceability.objects.count(), 2)

    def test_bulk_import_reports_bad_rows_and_keeps_the_good_ones(self):
        self.sign_in()
        answer = self.csv_upload(
            "pincode,city,estimated_days\n600001,Chennai,2\n12345,Short,1\n682001,Kochi,soon\n"
        )
        self.assertEqual(answer.status_code, 200, answer.data)
        self.assertEqual(answer.data["created"], 1)
        self.assertEqual(answer.data["error_count"], 2)
        self.assertFalse(PincodeServiceability.objects.filter(pincode="682001").exists())

    def test_bulk_import_refuses_a_file_without_a_pincode_column(self):
        self.sign_in()
        answer = self.csv_upload("city,state\nChennai,Tamil Nadu\n")
        self.assertEqual(answer.status_code, 400)

    def test_bulk_import_reads_rupees_into_paise(self):
        self.sign_in()
        self.csv_upload("pincode,shipping_fee_override\n600001,149.50\n")
        self.assertEqual(
            PincodeServiceability.objects.get(pincode="600001").shipping_fee_override_paise, 14950,
        )

    # ---- permissions ----

    def test_every_admin_shipping_endpoint_refuses_a_signed_out_visitor(self):
        for path in ("shipping-profiles", "shipping-zones", "pincodes"):
            self.assertIn(self.client.get(f"/api/v1/staff/{path}/").status_code, (401, 403))
            self.assertIn(self.client.post(f"/api/v1/staff/{path}/", {}, format="json").status_code,
                          (401, 403))

    def test_staff_without_the_shipping_permission_are_refused(self):
        clerk = get_user_model().objects.create_user("clerk", password="secret", is_staff=True)
        StaffProfile.objects.update_or_create(
            user=clerk, defaults={"role": "custom", "permissions": ["orders.view"]},
        )
        self.client.force_authenticate(clerk)
        self.assertEqual(self.client.get("/api/v1/staff/shipping-zones/").status_code, 403)
        self.assertEqual(self.csv_upload("pincode\n600001\n").status_code, 403)


class ShippingProfileAssignmentTests(TestCase):
    """Stage 3: which profile governs a product, and carts that span two."""

    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.staff = get_user_model().objects.create_user("prof", password="secret", is_staff=True)
        StaffProfile.objects.update_or_create(
            user=self.staff, defaults={"role": "owner", "permissions": ALL_PERMISSIONS},
        )
        self.default = ShippingProfile.objects.get(is_default=True)
        self.post_zone = ShippingZone.objects.create(
            profile=self.default, name="India", is_fallback=True,
        )
        ShippingRate.objects.create(zone=self.post_zone, name="Post",
                                    kind=ShippingRate.Kind.FLAT, amount_paise=9900)
        # A second profile for things that travel by freight.
        self.freight = ShippingProfile.objects.create(name="Freight", description="Bulky machines")
        self.freight_zone = ShippingZone.objects.create(
            profile=self.freight, name="India", is_fallback=True,
        )
        ShippingRate.objects.create(zone=self.freight_zone, name="Pallet",
                                    kind=ShippingRate.Kind.FLAT, amount_paise=150000)

        self.spool = Product.objects.create(slug="pla", name="PLA", category="Filament", status="active")
        self.spool_v = Variant.objects.create(product=self.spool, sku="P1", price_paise=129900,
                                              stock_on_hand=20, weight_grams=1000)
        self.printer = Product.objects.create(slug="big-printer", name="Big Printer",
                                              category="3D Printer", status="active")
        self.printer_v = Variant.objects.create(product=self.printer, sku="BP1", price_paise=4999900,
                                                stock_on_hand=5, weight_grams=40000)

    def sign_in(self):
        self.client.force_authenticate(self.staff)

    def ship(self, items, state="Kerala"):
        response = self.client.post("/api/v1/checkout/quote/",
                                    {"items": items, "state": state}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def spool_line(self, quantity=1):
        return {"productId": "pla", "option": "P1", "quantity": quantity}

    def printer_line(self, quantity=1):
        return {"productId": "big-printer", "option": "BP1", "quantity": quantity}

    # ---- assignment ----

    def test_a_product_belongs_to_the_default_until_it_is_moved(self):
        self.assertEqual(self.ship([self.spool_line()])["shipping_paise"], 9900)

    def test_moving_a_product_changes_what_it_costs_to_send(self):
        self.sign_in()
        moved = self.client.post(f"/api/v1/staff/shipping-profiles/{self.freight.id}/assign/",
                                 {"product_ids": [self.printer.id]}, format="json")
        self.assertEqual(moved.status_code, 200, moved.data)
        self.assertEqual(self.ship([self.printer_line()])["shipping_paise"], 150000)

    def test_a_product_cannot_sit_in_two_profiles_at_once(self):
        """One-to-one, so the second assignment moves it rather than duplicating."""
        self.sign_in()
        other = ShippingProfile.objects.create(name="Air")
        self.client.post(f"/api/v1/staff/shipping-profiles/{self.freight.id}/assign/",
                         {"product_ids": [self.printer.id]}, format="json")
        self.client.post(f"/api/v1/staff/shipping-profiles/{other.id}/assign/",
                         {"product_ids": [self.printer.id]}, format="json")
        self.assertEqual(ShippingProfileProduct.objects.filter(product=self.printer).count(), 1)
        self.assertEqual(ShippingProfileProduct.objects.get(product=self.printer).profile, other)

    def test_assigning_to_the_default_sends_a_product_home(self):
        """The default owns by absence, so going back deletes the row."""
        self.sign_in()
        self.client.post(f"/api/v1/staff/shipping-profiles/{self.freight.id}/assign/",
                         {"product_ids": [self.printer.id]}, format="json")
        self.client.post(f"/api/v1/staff/shipping-profiles/{self.default.id}/assign/",
                         {"product_ids": [self.printer.id]}, format="json")
        self.assertFalse(ShippingProfileProduct.objects.filter(product=self.printer).exists())
        self.assertEqual(self.ship([self.printer_line()])["shipping_paise"], 9900)

    def test_profile_products_listing_reads_the_default_as_the_remainder(self):
        self.sign_in()
        self.client.post(f"/api/v1/staff/shipping-profiles/{self.freight.id}/assign/",
                         {"product_ids": [self.printer.id]}, format="json")
        freight = self.client.get(f"/api/v1/staff/shipping-profiles/{self.freight.id}/products/")
        self.assertEqual([row["slug"] for row in freight.data["results"]], ["big-printer"])
        default = self.client.get(f"/api/v1/staff/shipping-profiles/{self.default.id}/products/")
        self.assertIn("pla", [row["slug"] for row in default.data["results"]])
        self.assertNotIn("big-printer", [row["slug"] for row in default.data["results"]])

    def test_assign_refuses_an_empty_or_unknown_selection(self):
        self.sign_in()
        url = f"/api/v1/staff/shipping-profiles/{self.freight.id}/assign/"
        self.assertEqual(self.client.post(url, {"product_ids": []}, format="json").status_code, 400)
        self.assertEqual(self.client.post(url, {}, format="json").status_code, 400)
        self.assertEqual(self.client.post(url, {"product_ids": [99999]}, format="json").status_code, 400)

    # ---- a cart that spans profiles ----

    def test_a_cart_spanning_profiles_pays_both_parcels(self):
        """Two profiles are two genuinely separate parcels, so the charges add."""
        self.sign_in()
        self.client.post(f"/api/v1/staff/shipping-profiles/{self.freight.id}/assign/",
                         {"product_ids": [self.printer.id]}, format="json")
        quoted = self.ship([self.spool_line(), self.printer_line()])
        self.assertEqual(quoted["shipping_paise"], 9900 + 150000)
        self.assertEqual(sorted(quoted["groups"]), ["Freight", "General shipping"])

    def test_one_unpriceable_profile_refuses_the_whole_order(self):
        """Shipping half a basket and dropping the rest is not an answer."""
        self.sign_in()
        self.client.post(f"/api/v1/staff/shipping-profiles/{self.freight.id}/assign/",
                         {"product_ids": [self.printer.id]}, format="json")
        self.freight_zone.rates.all().delete()
        quoted = self.ship([self.spool_line(), self.printer_line()])
        self.assertFalse(quoted["deliverable"])
        self.assertEqual(quoted["shipping_paise"], 0)
        # The spool alone is still fine, so the refusal is about the printer.
        self.assertTrue(self.ship([self.spool_line()])["deliverable"])

    def test_a_product_in_a_switched_off_profile_is_refused_not_quietly_defaulted(self):
        """Falling back to the default would charge the wrong price silently."""
        self.sign_in()
        self.client.post(f"/api/v1/staff/shipping-profiles/{self.freight.id}/assign/",
                         {"product_ids": [self.printer.id]}, format="json")
        self.freight.is_active = False
        self.freight.save(update_fields=["is_active"])
        self.assertFalse(self.ship([self.printer_line()])["deliverable"])

    def test_each_profile_judges_its_own_free_shipping_threshold(self):
        """A group's own subtotal clears its own threshold, not the basket's."""
        self.sign_in()
        self.client.post(f"/api/v1/staff/shipping-profiles/{self.freight.id}/assign/",
                         {"product_ids": [self.printer.id]}, format="json")
        # The spool's own lines are far below this, so postage still applies
        # even though the printer makes the basket enormous.
        self.post_zone.rates.update(free_over_paise=1000000)
        quoted = self.ship([self.spool_line(), self.printer_line()])
        self.assertEqual(quoted["shipping_paise"], 9900 + 150000)

    # ---- permissions ----

    def test_assignment_needs_the_shipping_permission(self):
        clerk = get_user_model().objects.create_user("clerk2", password="secret", is_staff=True)
        StaffProfile.objects.update_or_create(
            user=clerk, defaults={"role": "custom", "permissions": ["orders.view"]},
        )
        self.client.force_authenticate(clerk)
        url = f"/api/v1/staff/shipping-profiles/{self.freight.id}/assign/"
        self.assertEqual(self.client.post(url, {"product_ids": [self.printer.id]}, format="json").status_code, 403)
        self.assertEqual(self.client.get(f"/api/v1/staff/shipping-profiles/{self.freight.id}/products/").status_code, 403)


class CheckoutDeliveryTests(TestCase):
    """Stage 4: what checkout quotes, refuses, and keeps on the order."""

    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.profile = ShippingProfile.objects.get(is_default=True)
        self.zone = ShippingZone.objects.create(
            profile=self.profile, name="India", is_fallback=True,
        )
        self.rate = ShippingRate.objects.create(
            zone=self.zone, name="Standard post", kind=ShippingRate.Kind.FLAT,
            amount_paise=9900, min_delivery_days=3, max_delivery_days=6,
        )
        StoreSettings.objects.update_or_create(pk=1, defaults=dict(
            checkout_enabled=True, manual_payment_enabled=True, tax_policy_confirmed=True))
        self.product = Product.objects.create(slug="pla", name="PLA", category="Filament", status="active")
        self.variant = Variant.objects.create(product=self.product, sku="P1", price_paise=129900,
                                              stock_on_hand=20, weight_grams=1000)
        self.payload = {"items": [{"productId": "pla", "option": "P1", "quantity": 1}],
                        "pincode": "600001", "name": "Asha", "phone": "9876543210",
                        "address": "12 Main Street", "city": "Chennai", "state": "Tamil Nadu",
                        "payment_method": "manual", "whatsapp_opt_in": False}
        self.customer = Customer.objects.create(mobile="9876543210", email="a@example.com")
        session = self.client.session
        session[CUSTOMER_SESSION_KEY] = self.customer.id
        session.save()

    def quote(self, **extra):
        body = {"items": self.payload["items"], "pincode": "600001", "state": "Tamil Nadu"}
        body.update(extra)
        response = self.client.post("/api/v1/checkout/quote/", body, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def place(self, **extra):
        body = {**self.payload}
        body.update(extra)
        return self.client.post("/api/v1/orders/", body, format="json",
                                HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))

    # ---- what the shopper is told ----

    def test_quote_names_the_delivery_and_how_long_it_takes(self):
        quoted = self.quote()
        self.assertTrue(quoted["deliverable"])
        self.assertEqual(quoted["shipping_method"], "Standard post")
        self.assertEqual(quoted["shipping_zone"], "India")
        self.assertEqual(quoted["estimated_min_days"], 3)
        self.assertEqual(quoted["estimated_max_days"], 6)
        self.assertEqual(quoted["shipping_parcels"], [{
            "profile": "General shipping", "zone": "India", "method": "Standard post",
            "fee_paise": 9900, "min_delivery_days": 3, "max_delivery_days": 6,
        }])

    def test_an_address_with_no_rate_is_refused_with_nothing_to_charge(self):
        self.rate.delete()
        quoted = self.quote()
        self.assertFalse(quoted["deliverable"])
        self.assertEqual(quoted["shipping_parcels"], [])
        self.assertEqual(quoted["shipping_method"], "")
        self.assertEqual(self.place().status_code, 400)

    # ---- what the order keeps ----

    def test_the_order_records_how_it_was_delivered_and_what_was_promised(self):
        placed = self.place()
        self.assertEqual(placed.status_code, 201, placed.data)
        order = Order.objects.get()
        self.assertEqual(order.shipping_paise, 9900)
        self.assertEqual(order.shipping_method, "Standard post")
        self.assertEqual(order.shipping_zone_name, "India")
        self.assertEqual(order.estimated_min_days, 3)
        self.assertEqual(order.estimated_max_days, 6)

    def test_an_old_order_keeps_its_charge_when_the_rates_change_later(self):
        """A receipt must not be rewritten by next month's price list."""
        placed = self.place()
        self.assertEqual(placed.status_code, 201, placed.data)
        order = Order.objects.get()

        self.rate.name = "Renamed and dearer"
        self.rate.amount_paise = 49900
        self.rate.save(update_fields=["name", "amount_paise"])
        self.zone.name = "Renamed zone"
        self.zone.save(update_fields=["name"])

        order.refresh_from_db()
        self.assertEqual(order.shipping_paise, 9900)
        self.assertEqual(order.shipping_method, "Standard post")
        self.assertEqual(order.shipping_zone_name, "India")

    def test_the_order_survives_the_rate_being_deleted_outright(self):
        self.assertEqual(self.place().status_code, 201)
        order = Order.objects.get()
        self.rate.delete()
        self.zone.delete()
        order.refresh_from_db()
        self.assertEqual(order.shipping_method, "Standard post")
        self.assertEqual(order.shipping_paise, 9900)

    # ---- the charge is the server's to decide ----

    def test_a_shipping_charge_posted_by_the_browser_is_ignored(self):
        """Never trust a figure the page sent; price it again from the rates."""
        placed = self.place(shipping_paise=1, total_paise=1, shipping_method="Free ride")
        self.assertEqual(placed.status_code, 201, placed.data)
        order = Order.objects.get()
        self.assertEqual(order.shipping_paise, 9900)
        self.assertEqual(order.shipping_method, "Standard post")
        self.assertEqual(order.total_paise, 129900 + 9900)

    def test_the_charge_is_taken_again_at_placement_not_from_the_quote(self):
        """The rate can move between quoting and confirming; the later one wins."""
        self.assertEqual(self.quote()["shipping_paise"], 9900)
        self.rate.amount_paise = 19900
        self.rate.save(update_fields=["amount_paise"])
        self.assertEqual(self.place().status_code, 201)
        self.assertEqual(Order.objects.get().shipping_paise, 19900)

    # ---- pincode rules reach checkout ----

    def test_an_unserviceable_pincode_is_refused_at_checkout(self):
        PincodeServiceability.objects.create(
            pincode="600001", delivery_available=False, note="Not served.",
        )
        self.assertFalse(self.quote()["deliverable"])
        self.assertEqual(self.place().status_code, 400)

    def test_a_pincode_override_is_what_the_order_is_charged(self):
        PincodeServiceability.objects.create(pincode="600001", shipping_fee_override_paise=2500)
        self.assertEqual(self.quote()["shipping_paise"], 2500)
        self.assertEqual(self.place().status_code, 201)
        self.assertEqual(Order.objects.get().shipping_paise, 2500)

    def test_the_slowest_parcel_sets_the_estimate_for_the_whole_order(self):
        """An order is complete when its last parcel lands, not its first."""
        freight = ShippingProfile.objects.create(name="Freight")
        freight_zone = ShippingZone.objects.create(profile=freight, name="India", is_fallback=True)
        ShippingRate.objects.create(zone=freight_zone, name="Pallet",
                                    kind=ShippingRate.Kind.FLAT, amount_paise=150000,
                                    min_delivery_days=7, max_delivery_days=14)
        printer = Product.objects.create(slug="printer", name="Printer",
                                         category="3D Printer", status="active")
        Variant.objects.create(product=printer, sku="BP1", price_paise=4999900,
                               stock_on_hand=5, weight_grams=40000)
        ShippingProfileProduct.objects.create(product=printer, profile=freight)

        quoted = self.quote(items=[{"productId": "pla", "option": "P1", "quantity": 1},
                                   {"productId": "printer", "option": "BP1", "quantity": 1}])
        self.assertEqual(quoted["shipping_paise"], 9900 + 150000)
        self.assertEqual(quoted["estimated_max_days"], 14)
        self.assertEqual(quoted["estimated_min_days"], 7)
        self.assertEqual(len(quoted["shipping_parcels"]), 2)
        self.assertIn("Pallet", quoted["shipping_method"])
        self.assertIn("Standard post", quoted["shipping_method"])


class LocalDeliveryAndPickupTests(TestCase):
    """Stage 5: the shop's own rounds, and collection from the counter."""

    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.staff = get_user_model().objects.create_user("loc", password="secret", is_staff=True)
        StaffProfile.objects.update_or_create(
            user=self.staff, defaults={"role": "owner", "permissions": ALL_PERMISSIONS},
        )
        StoreSettings.objects.update_or_create(pk=1, defaults=dict(
            checkout_enabled=True, manual_payment_enabled=True, tax_policy_confirmed=True))
        profile = ShippingProfile.objects.get(is_default=True)
        zone = ShippingZone.objects.create(profile=profile, name="India", is_fallback=True)
        ShippingRate.objects.create(zone=zone, name="Post", kind=ShippingRate.Kind.FLAT,
                                    amount_paise=9900)
        self.product = Product.objects.create(slug="pla", name="PLA", category="Filament", status="active")
        Variant.objects.create(product=self.product, sku="P1", price_paise=129900,
                               stock_on_hand=20, weight_grams=1000)
        self.shop = StoreLocation.objects.create(
            name="Chennai counter", address="12 Mount Road", city="Chennai", state="Tamil Nadu",
            pincode="600001", is_default_origin=True, is_pickup_enabled=True,
            pickup_hours="Mon-Sat, 10am-7pm", pickup_ready_hours=4,
        )
        self.payload = {"items": [{"productId": "pla", "option": "P1", "quantity": 1}],
                        "pincode": "600001", "name": "Asha", "phone": "9876543210",
                        "address": "12 Main Street", "city": "Chennai", "state": "Tamil Nadu",
                        "payment_method": "manual", "whatsapp_opt_in": False}
        self.customer = Customer.objects.create(mobile="9876543210", email="a@example.com")
        session = self.client.session
        session[CUSTOMER_SESSION_KEY] = self.customer.id
        session.save()

    def local(self, **overrides):
        values = dict(location=self.shop, is_enabled=True, zone_name="Chennai same day",
                      pincodes=["600001", "600002"], delivery_charge_paise=4900,
                      estimated_time="Same day if ordered before 2pm")
        values.update(overrides)
        return LocalDeliverySettings.objects.create(**values)

    def quote(self, **extra):
        body = {"items": self.payload["items"], "pincode": "600001", "state": "Tamil Nadu"}
        body.update(extra)
        response = self.client.post("/api/v1/checkout/quote/", body, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def place(self, **extra):
        return self.client.post("/api/v1/orders/", {**self.payload, **extra}, format="json",
                                HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))

    # ---- what is on offer ----

    def test_collection_is_offered_free_beside_posting(self):
        offered = self.quote()["delivery_options"]
        self.assertTrue(offered["ship"]["available"])
        self.assertEqual(len(offered["pickup"]), 1)
        self.assertEqual(offered["pickup"][0]["fee_paise"], 0)
        self.assertIn("Chennai counter", offered["pickup"][0]["name"])
        self.assertEqual(offered["pickup"][0]["hours"], "Mon-Sat, 10am-7pm")

    def test_a_location_that_does_not_meet_customers_offers_no_collection(self):
        self.shop.is_pickup_enabled = False
        self.shop.save(update_fields=["is_pickup_enabled"])
        self.assertEqual(self.quote()["delivery_options"]["pickup"], [])

    def test_local_delivery_is_offered_only_where_the_shop_drives(self):
        self.local()
        inside = self.quote(pincode="600001")["delivery_options"]["local"]
        self.assertEqual(len(inside), 1)
        self.assertEqual(inside[0]["fee_paise"], 4900)
        self.assertEqual(self.quote(pincode="682001")["delivery_options"]["local"], [])

    def test_a_basket_under_the_minimum_is_not_offered_local_delivery(self):
        self.local(minimum_order_paise=500000)
        self.assertEqual(self.quote()["delivery_options"]["local"], [])

    def test_local_delivery_can_be_free_over_a_threshold(self):
        self.local(free_over_paise=100000)
        self.assertEqual(self.quote()["delivery_options"]["local"][0]["fee_paise"], 0)

    def test_collection_is_offered_even_where_no_courier_will_go(self):
        """The whole point of a counter: the post refusing does not close it."""
        ShippingRate.objects.all().delete()
        offered = self.quote()["delivery_options"]
        self.assertFalse(offered["ship"]["available"])
        self.assertEqual(len(offered["pickup"]), 1)

    # ---- choosing one ----

    def test_choosing_collection_charges_nothing_and_records_where(self):
        placed = self.place(delivery_mode="pickup", pickup_location=self.shop.id)
        self.assertEqual(placed.status_code, 201, placed.data)
        order = Order.objects.get()
        self.assertEqual(order.delivery_mode, "pickup")
        self.assertEqual(order.shipping_paise, 0)
        self.assertEqual(order.pickup_location, self.shop)
        self.assertEqual(order.pickup_location_name, "Chennai counter")
        self.assertEqual(order.total_paise, 129900)

    def test_choosing_local_delivery_charges_the_shop_s_own_rate(self):
        self.local()
        placed = self.place(delivery_mode="local", delivery_location=self.shop.id)
        self.assertEqual(placed.status_code, 201, placed.data)
        order = Order.objects.get()
        self.assertEqual(order.delivery_mode, "local")
        self.assertEqual(order.shipping_paise, 4900)
        self.assertEqual(order.shipping_method, "Chennai same day")

    def test_an_order_posts_by_default_exactly_as_it_did_before(self):
        """An older page that knows nothing of the other two still checks out."""
        self.assertEqual(self.place().status_code, 201)
        order = Order.objects.get()
        self.assertEqual(order.delivery_mode, "ship")
        self.assertEqual(order.shipping_paise, 9900)

    # ---- the choice is the server's to allow ----

    def test_collection_cannot_be_claimed_where_it_is_not_offered(self):
        self.shop.is_pickup_enabled = False
        self.shop.save(update_fields=["is_pickup_enabled"])
        refused = self.place(delivery_mode="pickup", pickup_location=self.shop.id)
        self.assertEqual(refused.status_code, 400)
        self.assertEqual(Order.objects.count(), 0)

    def test_local_delivery_cannot_be_claimed_outside_the_area(self):
        self.local(pincodes=["682001"])
        refused = self.place(delivery_mode="local", delivery_location=self.shop.id)
        self.assertEqual(refused.status_code, 400)
        self.assertEqual(Order.objects.count(), 0)

    def test_local_delivery_cannot_be_claimed_under_the_minimum(self):
        self.local(minimum_order_paise=500000)
        self.assertEqual(self.place(delivery_mode="local",
                                    delivery_location=self.shop.id).status_code, 400)

    def test_a_charge_posted_with_a_chosen_mode_is_still_ignored(self):
        self.local()
        placed = self.place(delivery_mode="local", delivery_location=self.shop.id,
                            shipping_paise=0, total_paise=1)
        self.assertEqual(placed.status_code, 201, placed.data)
        self.assertEqual(Order.objects.get().shipping_paise, 4900)

    # ---- admin ----

    def test_local_delivery_switched_on_needs_somewhere_to_drive_to(self):
        self.client.force_authenticate(self.staff)
        url = f"/api/v1/staff/locations/{self.shop.id}/local-delivery/"
        refused = self.client.put(url, {"is_enabled": True, "pincodes": []}, format="json")
        self.assertEqual(refused.status_code, 400)
        self.assertIn("pincodes", refused.data)
        ok = self.client.put(url, {"is_enabled": True, "pincodes": ["600001"],
                                   "zone_name": "Chennai", "delivery_charge_paise": 4900},
                             format="json")
        self.assertEqual(ok.status_code, 200, ok.data)

    def test_a_counter_offering_collection_needs_an_address(self):
        self.client.force_authenticate(self.staff)
        made = self.client.post("/api/v1/staff/locations/",
                                {"name": "Pop-up", "is_pickup_enabled": True}, format="json")
        self.assertEqual(made.status_code, 400)
        self.assertIn("address", made.data)

    def test_a_location_with_collected_orders_cannot_be_deleted(self):
        self.place(delivery_mode="pickup", pickup_location=self.shop.id)
        self.client.force_authenticate(self.staff)
        refused = self.client.delete(f"/api/v1/staff/locations/{self.shop.id}/")
        self.assertEqual(refused.status_code, 400)
        self.assertTrue(StoreLocation.objects.filter(pk=self.shop.pk).exists())

    def test_location_endpoints_need_the_shipping_permission(self):
        clerk = get_user_model().objects.create_user("clerk3", password="secret", is_staff=True)
        StaffProfile.objects.update_or_create(
            user=clerk, defaults={"role": "custom", "permissions": ["orders.view"]},
        )
        self.client.force_authenticate(clerk)
        self.assertEqual(self.client.get("/api/v1/staff/locations/").status_code, 403)
        self.assertEqual(self.client.get(
            f"/api/v1/staff/locations/{self.shop.id}/local-delivery/").status_code, 403)


class DeliveryCalendarTests(TestCase):
    """Stage 6: working days, cutoffs, holidays and the dates they produce."""

    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.staff = get_user_model().objects.create_user("cal", password="secret", is_staff=True)
        StaffProfile.objects.update_or_create(
            user=self.staff, defaults={"role": "owner", "permissions": ALL_PERMISSIONS},
        )
        self.rule = DeliveryEstimateRule.objects.create(
            zone=None, processing_days=1, min_transit_days=2, max_transit_days=4,
            working_days=[0, 1, 2, 3, 4, 5],          # Monday to Saturday
            cutoff_time=dt_time(14, 0),
        )

    def at(self, text):
        """A moment in the shop's own timezone, which is what the rule reads."""
        naive = datetime.strptime(text, "%Y-%m-%d %H:%M")
        return timezone.make_aware(naive, timezone.get_current_timezone())

    # ---- counting ----

    def test_a_weekend_is_stepped_over_not_counted(self):
        """Friday morning, one processing day: out on Saturday, not Sunday."""
        # 2026-11-13 is a Friday.
        estimate = estimate_for(None, self.at("2026-11-13 09:00"))
        self.assertEqual(estimate["dispatch_date"].isoformat(), "2026-11-14")   # Saturday
        # Sunday is shut, so two transit days land on Tuesday.
        self.assertEqual(estimate["earliest_date"].isoformat(), "2026-11-17")
        self.assertEqual(estimate["latest_date"].isoformat(), "2026-11-19")

    def test_a_shop_closed_on_saturday_waits_for_monday(self):
        self.rule.working_days = [0, 1, 2, 3, 4]
        self.rule.save(update_fields=["working_days"])
        estimate = estimate_for(None, self.at("2026-11-13 09:00"))
        self.assertEqual(estimate["dispatch_date"].isoformat(), "2026-11-16")   # Monday

    def test_past_the_cutoff_counts_from_tomorrow(self):
        """What makes "order before 2pm" mean anything."""
        before = estimate_for(None, self.at("2026-11-12 13:59"))
        after = estimate_for(None, self.at("2026-11-12 14:00"))
        self.assertEqual(before["dispatch_date"].isoformat(), "2026-11-13")
        self.assertEqual(after["dispatch_date"].isoformat(), "2026-11-14")

    def test_a_holiday_is_skipped_like_a_closed_day(self):
        DeliveryHoliday.objects.create(date=date(2026, 11, 14), name="Festival")
        estimate = estimate_for(None, self.at("2026-11-13 09:00"))
        # Saturday the 14th is shut, Sunday too, so dispatch slides to Monday.
        self.assertEqual(estimate["dispatch_date"].isoformat(), "2026-11-16")

    def test_no_processing_time_means_the_first_open_day(self):
        self.rule.processing_days = 0
        self.rule.save(update_fields=["processing_days"])
        # Sunday: the shop is shut, so "no processing" still means Monday.
        self.assertEqual(
            estimate_for(None, self.at("2026-11-15 09:00"))["dispatch_date"].isoformat(),
            "2026-11-16",
        )

    def test_a_rule_saved_with_no_open_days_falls_back_rather_than_hanging(self):
        """An unconfigured list is "not set", not "never open"."""
        self.rule.working_days = []
        self.rule.save(update_fields=["working_days"])
        self.assertEqual(self.rule.open_weekdays, [0, 1, 2, 3, 4, 5])
        self.assertIsNotNone(estimate_for(None, self.at("2026-11-13 09:00")))

    # ---- which rule answers ----

    def test_a_zone_with_its_own_rule_overrides_the_shop_s(self):
        profile = ShippingProfile.objects.get(is_default=True)
        far = ShippingZone.objects.create(profile=profile, name="Islands", states=["Lakshadweep"])
        DeliveryEstimateRule.objects.create(zone=far, processing_days=1,
                                            min_transit_days=9, max_transit_days=12,
                                            working_days=[0, 1, 2, 3, 4, 5])
        general = estimate_for(None, self.at("2026-11-13 09:00"))
        island = estimate_for(far, self.at("2026-11-13 09:00"))
        self.assertLess(general["latest_date"], island["latest_date"])
        self.assertEqual(island["max_transit_days"], 12)

    def test_no_rule_at_all_gives_no_date_rather_than_a_guess(self):
        DeliveryEstimateRule.objects.all().delete()
        self.assertIsNone(estimate_for(None, self.at("2026-11-13 09:00")))

    # ---- admin ----

    def test_the_editor_refuses_a_rule_that_can_never_come_round(self):
        self.client.force_authenticate(self.staff)
        refused = self.client.patch(f"/api/v1/staff/delivery-estimates/{self.rule.id}/",
                                    {"working_days": []}, format="json")
        self.assertEqual(refused.status_code, 400)
        self.assertIn("working_days", refused.data)

    def test_the_editor_refuses_an_inverted_transit_window(self):
        self.client.force_authenticate(self.staff)
        refused = self.client.patch(f"/api/v1/staff/delivery-estimates/{self.rule.id}/",
                                    {"min_transit_days": 9, "max_transit_days": 2}, format="json")
        self.assertEqual(refused.status_code, 400)

    def test_a_second_rule_for_the_same_zone_is_refused(self):
        self.client.force_authenticate(self.staff)
        refused = self.client.post("/api/v1/staff/delivery-estimates/",
                                   {"processing_days": 1, "min_transit_days": 1,
                                    "max_transit_days": 3, "working_days": [0, 1, 2]},
                                   format="json")
        self.assertEqual(refused.status_code, 400)
        self.assertIn("zone", refused.data)

    def test_preview_shows_the_owner_the_dates_they_are_promising(self):
        self.client.force_authenticate(self.staff)
        shown = self.client.get(f"/api/v1/staff/delivery-estimates/{self.rule.id}/preview/")
        self.assertEqual(shown.status_code, 200)
        self.assertIn("dispatch_date", shown.data)
        self.assertIn("latest_date", shown.data)

    def test_holidays_list_looks_forward_unless_asked_otherwise(self):
        self.client.force_authenticate(self.staff)
        DeliveryHoliday.objects.create(date=date(2020, 1, 1), name="Long gone")
        DeliveryHoliday.objects.create(date=date(2099, 1, 1), name="Still ahead")
        ahead = self.client.get("/api/v1/staff/holidays/")
        self.assertEqual([row["name"] for row in ahead.data["results"]], ["Still ahead"])
        every = self.client.get("/api/v1/staff/holidays/?all=1")
        self.assertEqual(len(every.data["results"]), 2)

    # ---- packages ----

    def test_a_box_needs_all_three_sides(self):
        self.client.force_authenticate(self.staff)
        refused = self.client.post("/api/v1/staff/packages/",
                                   {"name": "Small box", "kind": "box",
                                    "length_cm": 20, "width_cm": 0, "height_cm": 10},
                                   format="json")
        self.assertEqual(refused.status_code, 400)
        ok = self.client.post("/api/v1/staff/packages/",
                              {"name": "Small box", "kind": "box", "length_cm": 20,
                               "width_cm": 15, "height_cm": 10, "empty_weight_grams": 120},
                              format="json")
        self.assertEqual(ok.status_code, 201, ok.data)

    def test_an_envelope_needs_no_height(self):
        self.client.force_authenticate(self.staff)
        made = self.client.post("/api/v1/staff/packages/",
                                {"name": "Document envelope", "kind": "envelope"}, format="json")
        self.assertEqual(made.status_code, 201, made.data)

    def test_only_one_package_can_be_the_default(self):
        ShippingPackage.objects.create(name="A", is_default=True)
        with self.assertRaises(Exception):
            ShippingPackage.objects.create(name="B", is_default=True)

    def test_package_and_estimate_endpoints_need_the_shipping_permission(self):
        clerk = get_user_model().objects.create_user("clerk6", password="secret", is_staff=True)
        StaffProfile.objects.update_or_create(
            user=clerk, defaults={"role": "custom", "permissions": ["orders.view"]},
        )
        self.client.force_authenticate(clerk)
        for path in ("packages", "delivery-estimates", "holidays"):
            self.assertEqual(self.client.get(f"/api/v1/staff/{path}/").status_code, 403)


class CheckoutDeliveryDateTests(TestCase):
    """The dates reach the shopper, and stay on the order afterwards."""

    def setUp(self):
        cache.clear()
        self.client = APIClient()
        StoreSettings.objects.update_or_create(pk=1, defaults=dict(
            checkout_enabled=True, manual_payment_enabled=True, tax_policy_confirmed=True))
        profile = ShippingProfile.objects.get(is_default=True)
        zone = ShippingZone.objects.create(profile=profile, name="India", is_fallback=True)
        ShippingRate.objects.create(zone=zone, name="Post", kind=ShippingRate.Kind.FLAT,
                                    amount_paise=9900, min_delivery_days=3, max_delivery_days=6)
        DeliveryEstimateRule.objects.create(zone=None, processing_days=1, min_transit_days=2,
                                            max_transit_days=4, working_days=[0, 1, 2, 3, 4, 5])
        product = Product.objects.create(slug="pla", name="PLA", category="Filament", status="active")
        Variant.objects.create(product=product, sku="P1", price_paise=129900, stock_on_hand=9)
        self.payload = {"items": [{"productId": "pla", "option": "P1", "quantity": 1}],
                        "pincode": "600001", "name": "Asha", "phone": "9876543210",
                        "address": "12 Main Street", "city": "Chennai", "state": "Tamil Nadu",
                        "payment_method": "manual", "whatsapp_opt_in": False}
        customer = Customer.objects.create(mobile="9876543210", email="a@example.com")
        session = self.client.session
        session[CUSTOMER_SESSION_KEY] = customer.id
        session.save()

    def test_the_quote_carries_real_dates(self):
        quoted = self.client.post("/api/v1/checkout/quote/",
                                  {"items": self.payload["items"], "state": "Tamil Nadu"},
                                  format="json")
        estimate = quoted.data["delivery_estimate"]
        self.assertIsNotNone(estimate)
        for key in ("dispatch_date", "earliest_date", "latest_date"):
            # ISO strings, ready for the page to render without reformatting.
            self.assertRegex(estimate[key], r"^\d{4}-\d{2}-\d{2}$")

    def test_the_order_keeps_the_dates_it_promised(self):
        placed = self.client.post("/api/v1/orders/", self.payload, format="json",
                                  HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        self.assertEqual(placed.status_code, 201, placed.data)
        order = Order.objects.get()
        self.assertIsNotNone(order.estimated_dispatch_date)
        self.assertIsNotNone(order.estimated_delivery_date)
        self.assertGreaterEqual(order.estimated_delivery_date, order.estimated_dispatch_date)

    def test_an_order_placed_with_no_rule_simply_has_no_promised_date(self):
        DeliveryEstimateRule.objects.all().delete()
        placed = self.client.post("/api/v1/orders/", self.payload, format="json",
                                  HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        self.assertEqual(placed.status_code, 201, placed.data)
        order = Order.objects.get()
        self.assertIsNone(order.estimated_delivery_date)
        self.assertEqual(order.shipping_paise, 9900)


class ShipmentTrackingTests(TestCase):
    """Stage 7: parcels move on their own; the order follows at two points."""

    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.staff = get_user_model().objects.create_user("ship7", password="secret", is_staff=True)
        StaffProfile.objects.update_or_create(
            user=self.staff, defaults={"role": "owner", "permissions": ALL_PERMISSIONS},
        )
        StoreSettings.objects.update_or_create(pk=1, defaults=dict(
            checkout_enabled=True, manual_payment_enabled=True, tax_policy_confirmed=True))
        profile = ShippingProfile.objects.get(is_default=True)
        zone = ShippingZone.objects.create(profile=profile, name="India", is_fallback=True)
        ShippingRate.objects.create(zone=zone, name="Post", kind=ShippingRate.Kind.FLAT,
                                    amount_paise=9900)
        self.product = Product.objects.create(slug="pla", name="PLA", category="Filament", status="active")
        self.variant = Variant.objects.create(product=self.product, sku="P1",
                                              price_paise=129900, stock_on_hand=20)
        customer = Customer.objects.create(mobile="9876543210", email="a@example.com")
        session = self.client.session
        session[CUSTOMER_SESSION_KEY] = customer.id
        session.save()
        placed = self.client.post("/api/v1/orders/", {
            "items": [{"productId": "pla", "option": "P1", "quantity": 3}],
            "pincode": "600001", "name": "Asha", "phone": "9876543210",
            "address": "12 Main Street", "city": "Chennai", "state": "Tamil Nadu",
            "payment_method": "manual", "whatsapp_opt_in": False,
        }, format="json", HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        self.assertEqual(placed.status_code, 201, placed.data)
        self.order = Order.objects.get()
        self.line = self.order.items.first()
        self.order.payment_status = Order.PaymentStatus.PAID
        self.order.status = Order.Status.PACKED
        self.order.save(update_fields=["payment_status", "status"])
        self.carrier = ShippingCarrier.objects.create(
            name="Delhivery", tracking_url_template="https://track.example.com/{tracking_number}",
        )
        self.client.force_authenticate(self.staff)

    def pack(self, **extra):
        body = {"order": self.order.id, "carrier": self.carrier.id, "tracking_number": "AWB123"}
        body.update(extra)
        return self.client.post("/api/v1/staff/shipments/", body, format="json")

    def move(self, shipment_id, status, **extra):
        return self.client.post(f"/api/v1/staff/shipments/{shipment_id}/event/",
                                {"status": status, **extra}, format="json")

    # ---- packing ----

    def test_a_parcel_takes_everything_left_when_no_lines_are_named(self):
        made = self.pack()
        self.assertEqual(made.status_code, 201, made.data)
        self.assertEqual(made.data["items"][0]["quantity"], 3)
        self.assertEqual(made.data["status"], "pending")
        self.assertEqual(made.data["carrier_name"], "Delhivery")

    def test_the_second_parcel_only_gets_what_the_first_left(self):
        self.assertEqual(self.pack(lines={str(self.line.id): 1}).status_code, 201)
        outstanding = self.client.get(f"/api/v1/staff/shipments/outstanding/?order={self.order.id}")
        self.assertEqual(outstanding.data["lines"][0]["remaining"], 2)
        second = self.pack()
        self.assertEqual(second.data["items"][0]["quantity"], 2)
        # Nothing left, so a third parcel has nothing to carry.
        self.assertEqual(self.pack().status_code, 400)

    def test_a_parcel_cannot_hold_more_than_was_ordered(self):
        refused = self.pack(lines={str(self.line.id): 9})
        self.assertEqual(refused.status_code, 400)
        self.assertEqual(Shipment.objects.count(), 0)

    def test_a_returned_parcel_gives_its_contents_back_to_be_sent_again(self):
        made = self.pack()
        self.move(made.data["id"], "shipped")
        self.move(made.data["id"], "returned")
        outstanding = self.client.get(f"/api/v1/staff/shipments/outstanding/?order={self.order.id}")
        self.assertEqual(outstanding.data["lines"][0]["remaining"], 3)
        self.assertEqual(self.pack().status_code, 201)

    # ---- the order follows, but only at two points ----

    def test_the_order_ships_only_when_every_line_is_on_its_way(self):
        part = self.pack(lines={str(self.line.id): 1})
        self.move(part.data["id"], "shipped")
        self.order.refresh_from_db()
        # Half the order is still on the bench, so it is not a shipped order.
        self.assertEqual(self.order.status, Order.Status.PACKED)

        rest = self.pack()
        self.move(rest.data["id"], "shipped")
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.SHIPPED)

    def test_movement_between_dispatch_and_arrival_leaves_the_order_alone(self):
        """The courier's business changes no stock, so the order does not move."""
        made = self.pack()
        self.move(made.data["id"], "shipped")
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.SHIPPED)
        for state in ("in_transit", "out_for_delivery"):
            self.move(made.data["id"], state)
            self.order.refresh_from_db()
            self.assertEqual(self.order.status, Order.Status.SHIPPED)

    def test_the_order_is_delivered_when_every_parcel_is(self):
        first = self.pack(lines={str(self.line.id): 1})
        second = self.pack()
        for parcel in (first, second):
            self.move(parcel.data["id"], "shipped")
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.SHIPPED)

        self.move(first.data["id"], "delivered")
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.SHIPPED)   # one still out
        self.move(second.data["id"], "delivered")
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.DELIVERED)

    def test_a_failed_delivery_moves_the_order_nowhere(self):
        """It is usually re-attempted, and moving it hides it from the queue."""
        made = self.pack()
        self.move(made.data["id"], "shipped")
        self.move(made.data["id"], "failed", note="Nobody home")
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.SHIPPED)
        self.assertEqual(Shipment.objects.get(pk=made.data["id"]).status, "failed")

    def test_fulfilment_never_disturbs_committed_stock(self):
        """The whole reason shipments are kept apart from Order.status."""
        made = self.pack()
        before = Variant.objects.get(pk=self.variant.pk).available
        for state in ("shipped", "in_transit", "out_for_delivery"):
            self.move(made.data["id"], state)
        self.variant.refresh_from_db()
        # Shipping releases the commitment exactly once, at the order level,
        # and the courier updates after it change nothing further.
        after_first = Variant.objects.get(pk=self.variant.pk).available
        self.move(made.data["id"], "delivered")
        self.assertEqual(Variant.objects.get(pk=self.variant.pk).available, after_first)
        self.assertGreaterEqual(after_first, before)

    # ---- history ----

    def test_history_is_kept_and_never_rewritten(self):
        made = self.pack()
        self.move(made.data["id"], "shipped", note="Picked up")
        self.move(made.data["id"], "in_transit", note="At Chennai hub", location="Chennai")
        detail = self.client.get(f"/api/v1/staff/shipments/{made.data['id']}/")
        states = [event["status"] for event in detail.data["events"]]
        self.assertEqual(states, ["in_transit", "shipped", "pending"])
        self.assertEqual(detail.data["events"][0]["location"], "Chennai")
        self.assertEqual(detail.data["events"][0]["recorded_by_name"], "ship7")

    def test_a_settled_parcel_cannot_be_moved_again(self):
        made = self.pack()
        self.move(made.data["id"], "delivered")
        refused = self.move(made.data["id"], "in_transit")
        self.assertEqual(refused.status_code, 400)

    def test_the_parcel_status_cannot_be_written_round_its_history(self):
        made = self.pack()
        self.client.patch(f"/api/v1/staff/shipments/{made.data['id']}/",
                          {"status": "delivered"}, format="json")
        self.assertEqual(Shipment.objects.get(pk=made.data["id"]).status, "pending")

    def test_dispatch_and_delivery_times_are_stamped_from_the_events(self):
        made = self.pack()
        self.move(made.data["id"], "shipped")
        parcel = Shipment.objects.get(pk=made.data["id"])
        self.assertIsNotNone(parcel.dispatched_at)
        self.assertIsNone(parcel.delivered_at)
        self.move(made.data["id"], "delivered")
        parcel.refresh_from_db()
        self.assertIsNotNone(parcel.delivered_at)

    # ---- carriers ----

    def test_a_tracking_link_is_built_from_the_carrier_template(self):
        made = self.pack()
        self.assertEqual(self.client.get(f"/api/v1/staff/shipments/{made.data['id']}/").data["link"],
                         "https://track.example.com/AWB123")

    def test_a_carrier_never_stores_a_secret_only_the_name_of_one(self):
        refused = self.client.post("/api/v1/staff/carriers/",
                                   {"name": "Shiprocket", "credentials_env": "sk_live_abc 123"},
                                   format="json")
        self.assertEqual(refused.status_code, 400)
        ok = self.client.post("/api/v1/staff/carriers/",
                              {"name": "Shiprocket", "credentials_env": "SHIPROCKET_TOKEN"},
                              format="json")
        self.assertEqual(ok.status_code, 201, ok.data)

    def test_a_tracking_template_must_say_where_the_number_goes(self):
        refused = self.client.post("/api/v1/staff/carriers/",
                                   {"name": "DTDC", "tracking_url_template": "https://dtdc.in/track"},
                                   format="json")
        self.assertEqual(refused.status_code, 400)

    def test_test_connection_admits_nothing_is_connected(self):
        answer = self.client.post(f"/api/v1/staff/carriers/{self.carrier.id}/test-connection/")
        self.assertEqual(answer.status_code, 200)
        self.assertFalse(answer.data["connected"])

    def test_a_carrier_that_carried_parcels_cannot_be_deleted(self):
        self.pack()
        refused = self.client.delete(f"/api/v1/staff/carriers/{self.carrier.id}/")
        self.assertEqual(refused.status_code, 400)

    # ---- the old dispatch screen still works and now leaves a parcel ----

    def test_dispatching_by_hand_records_a_parcel_too(self):
        done = self.client.post(f"/api/v1/staff/orders/{self.order.id}/ship_manually/",
                                {"courier": "Delhivery", "tracking_number": "AWB999"},
                                format="json")
        self.assertEqual(done.status_code, 200, done.data)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.SHIPPED)
        parcel = Shipment.objects.get(order=self.order)
        self.assertEqual(parcel.tracking_number, "AWB999")
        self.assertEqual(parcel.status, "shipped")
        self.assertEqual(parcel.carrier, self.carrier)

    # ---- permissions ----

    def test_shipments_need_the_booking_permission(self):
        clerk = get_user_model().objects.create_user("clerk7", password="secret", is_staff=True)
        StaffProfile.objects.update_or_create(
            user=clerk, defaults={"role": "custom", "permissions": ["orders.view"]},
        )
        self.client.force_authenticate(clerk)
        self.assertEqual(self.client.get("/api/v1/staff/shipments/").status_code, 403)
        self.assertEqual(self.client.post("/api/v1/staff/shipments/",
                                          {"order": self.order.id}, format="json").status_code, 403)

    def test_nothing_about_parcels_is_served_to_a_shopper(self):
        """The owner does not want customers tracking orders."""
        self.client.force_authenticate(None)
        for path in (f"/api/v1/staff/shipments/", f"/api/v1/staff/carriers/"):
            self.assertIn(self.client.get(path).status_code, (401, 403))
        history = self.client.get("/api/v1/account/orders/")
        self.assertNotIn("shipments", json.dumps(history.data))


class ShippingReportTests(TestCase):
    """Stage 8: counting parcels and money without inventing either."""

    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.staff = get_user_model().objects.create_user("rep", password="secret", is_staff=True)
        StaffProfile.objects.update_or_create(
            user=self.staff, defaults={"role": "owner", "permissions": ALL_PERMISSIONS},
        )
        self.carrier = ShippingCarrier.objects.create(name="Delhivery")
        self.other = ShippingCarrier.objects.create(name="DTDC")
        self.product = Product.objects.create(slug="pla", name="PLA", category="Filament", status="active")
        self.variant = Variant.objects.create(product=self.product, sku="P1",
                                              price_paise=100000, stock_on_hand=99)
        self.client.force_authenticate(self.staff)

    def an_order(self, *, paid=True, shipping=9900, zone="India"):
        order = Order.objects.create(
            idempotency_key=uuid.uuid4(), request_hash="x", guest_name="Asha",
            mobile="9876543210", street_address="12 Main", city="Chennai",
            state="Tamil Nadu", pincode="600001",
            payment_method=Order.PaymentMethod.MANUAL,
            payment_status=Order.PaymentStatus.PAID if paid else Order.PaymentStatus.PENDING,
            subtotal_paise=100000, shipping_paise=shipping, total_paise=100000 + shipping,
            shipping_zone_name=zone,
        )
        OrderItem.objects.create(order=order, variant=self.variant, sku="P1", name="PLA",
                                 unit_price_paise=100000, quantity=1, line_total_paise=100000)
        return order

    def a_parcel(self, order, *, status="pending", cost=None, carrier=None,
                 dispatched=None, delivered=None):
        parcel = Shipment.objects.create(
            order=order, status=status, carrier=carrier or self.carrier,
            carrier_name=(carrier or self.carrier).name, cost_paise=cost,
            dispatched_at=dispatched, delivered_at=delivered,
        )
        ShipmentItem.objects.create(shipment=parcel, order_item=order.items.first(), quantity=1)
        return parcel

    def report(self, **params):
        query = "&".join(f"{k}={v}" for k, v in params.items())
        answer = self.client.get(f"/api/v1/staff/shipping-report/?{query}")
        self.assertEqual(answer.status_code, 200, answer.data)
        return answer.data

    # ---- counting parcels ----

    def test_parcels_are_counted_by_state(self):
        order = self.an_order()
        self.a_parcel(order, status="pending")
        self.a_parcel(order, status="shipped")
        self.a_parcel(order, status="in_transit")
        self.a_parcel(order, status="failed")
        self.a_parcel(order, status="returned")
        counts = self.report()["shipments"]
        self.assertEqual(counts["total"], 5)
        self.assertEqual(counts["pending"], 1)
        self.assertEqual(counts["in_flight"], 2)       # shipped + in transit
        self.assertEqual(counts["failed"], 1)
        self.assertEqual(counts["returned"], 1)

    # ---- averages that admit what they rest on ----

    def test_delivery_time_is_measured_only_over_parcels_that_arrived(self):
        order = self.an_order()
        now = timezone.now()
        self.a_parcel(order, status="delivered",
                      dispatched=now - timedelta(days=4), delivered=now)
        self.a_parcel(order, status="delivered",
                      dispatched=now - timedelta(days=2), delivered=now)
        # Still out, so it cannot have an arrival time and must not be averaged.
        self.a_parcel(order, status="in_transit", dispatched=now - timedelta(days=30))
        timing = self.report()["delivery_time"]
        self.assertEqual(timing["average_days"], 3.0)
        self.assertEqual(timing["measured_over"], 2)

    def test_no_arrivals_gives_no_average_rather_than_zero(self):
        self.a_parcel(self.an_order(), status="shipped")
        timing = self.report()["delivery_time"]
        self.assertIsNone(timing["average_days"])
        self.assertEqual(timing["measured_over"], 0)

    def test_an_unbilled_parcel_is_not_counted_as_free(self):
        """Treating unknown as zero would flatter the margin."""
        order = self.an_order()
        self.a_parcel(order, cost=5000)
        self.a_parcel(order, cost=None)
        money = self.report()["money"]
        self.assertEqual(money["carrier_cost_paise"], 5000)
        self.assertEqual(money["cost_known_for"], 1)

    # ---- money follows paid orders, not parcels ----

    def test_only_paid_orders_count_as_collected(self):
        self.an_order(paid=True, shipping=9900)
        self.an_order(paid=False, shipping=9900)
        money = self.report()["money"]
        self.assertEqual(money["collected_paise"], 9900)
        self.assertEqual(money["collected_over_orders"], 1)

    def test_margin_is_what_was_collected_less_what_was_billed(self):
        order = self.an_order(shipping=9900)
        self.a_parcel(order, cost=6000)
        money = self.report()["money"]
        self.assertEqual(money["margin_paise"], 3900)

    # ---- filters ----

    def test_filtering_by_carrier(self):
        order = self.an_order()
        self.a_parcel(order, carrier=self.carrier)
        self.a_parcel(order, carrier=self.other)
        self.assertEqual(self.report(carrier=self.carrier.id)["shipments"]["total"], 1)
        self.assertEqual(self.report()["shipments"]["total"], 2)

    def test_filtering_by_zone_and_status(self):
        here = self.an_order(zone="South")
        away = self.an_order(zone="North")
        self.a_parcel(here, status="delivered")
        self.a_parcel(away, status="failed")
        self.assertEqual(self.report(zone="South")["shipments"]["total"], 1)
        self.assertEqual(self.report(status="failed")["shipments"]["total"], 1)

    def test_a_date_range_excludes_what_falls_outside_it(self):
        order = self.an_order()
        old = self.a_parcel(order)
        Shipment.objects.filter(pk=old.pk).update(
            created_at=timezone.now() - timedelta(days=200))
        self.assertEqual(self.report()["shipments"]["total"], 0)
        long_ago = (timezone.localdate() - timedelta(days=300)).isoformat()
        self.assertEqual(self.report(**{"from": long_ago})["shipments"]["total"], 1)

    def test_a_backwards_or_enormous_range_is_refused(self):
        today = timezone.localdate().isoformat()
        backwards = self.client.get(
            f"/api/v1/staff/shipping-report/?from={today}&to=2020-01-01")
        self.assertEqual(backwards.status_code, 400)
        huge = self.client.get(
            f"/api/v1/staff/shipping-report/?from=2000-01-01&to={today}")
        self.assertEqual(huge.status_code, 400)
        malformed = self.client.get("/api/v1/staff/shipping-report/?from=last-tuesday")
        self.assertEqual(malformed.status_code, 400)

    # ---- breakdowns ----

    def test_breakdowns_name_what_was_not_recorded_rather_than_hiding_it(self):
        order = self.an_order(zone="")
        parcel = self.a_parcel(order)
        Shipment.objects.filter(pk=parcel.pk).update(carrier=None, carrier_name="")
        report = self.report()
        self.assertEqual(report["by_carrier"][0]["carrier"], "Not recorded")
        self.assertEqual(report["by_zone"][0]["zone"], "Not recorded")

    # ---- permissions ----

    def test_the_report_needs_the_reports_permission(self):
        clerk = get_user_model().objects.create_user("clerk8", password="secret", is_staff=True)
        StaffProfile.objects.update_or_create(
            user=clerk, defaults={"role": "custom", "permissions": ["shipping.book"]},
        )
        self.client.force_authenticate(clerk)
        self.assertEqual(self.client.get("/api/v1/staff/shipping-report/").status_code, 403)

    def test_a_shopper_cannot_read_the_report(self):
        self.client.force_authenticate(None)
        self.assertIn(self.client.get("/api/v1/staff/shipping-report/").status_code, (401, 403))


class FulfilmentNotificationTests(TestCase):
    """Stage 9: telling the customer, through the outbox that already exists."""

    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.staff = get_user_model().objects.create_user("note9", password="secret", is_staff=True)
        StaffProfile.objects.update_or_create(
            user=self.staff, defaults={"role": "owner", "permissions": ALL_PERMISSIONS},
        )
        self.product = Product.objects.create(slug="pla", name="PLA", category="Filament", status="active")
        self.variant = Variant.objects.create(product=self.product, sku="P1",
                                              price_paise=100000, stock_on_hand=50)
        self.order = Order.objects.create(
            idempotency_key=uuid.uuid4(), request_hash="x", guest_name="Asha",
            email="asha@example.com", mobile="9876543210", whatsapp_opt_in=True,
            street_address="12 Main", city="Chennai", state="Tamil Nadu", pincode="600001",
            payment_method=Order.PaymentMethod.MANUAL, payment_status=Order.PaymentStatus.PAID,
            subtotal_paise=100000, shipping_paise=9900, total_paise=109900,
            status=Order.Status.PACKED, estimated_delivery_date=date(2026, 11, 10),
        )
        OrderItem.objects.create(order=self.order, variant=self.variant, sku="P1", name="PLA",
                                 unit_price_paise=100000, quantity=1, line_total_paise=100000)
        self.parcel = create_shipment(self.order, tracking_number="AWB001", user=self.staff)
        self.client.force_authenticate(self.staff)

    def raised(self, event_type, channel="email"):
        return NotificationEvent.objects.filter(
            order=self.order, event_type=event_type, channel=channel).exists()

    # ---- what raises a message ----

    def test_out_for_delivery_tells_the_customer(self):
        record_event(self.parcel, Shipment.Status.SHIPPED)
        record_event(self.parcel, Shipment.Status.OUT_FOR_DELIVERY)
        self.assertTrue(self.raised("order_out_for_delivery"))
        self.assertTrue(self.raised("order_out_for_delivery", "whatsapp"))

    def test_a_failed_delivery_tells_the_customer_but_moves_nothing(self):
        record_event(self.parcel, Shipment.Status.SHIPPED)
        self.order.refresh_from_db()
        was = self.order.status
        record_event(self.parcel, Shipment.Status.FAILED, note="Nobody home")
        self.assertTrue(self.raised("order_delivery_failed"))
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, was)

    def test_the_first_tracking_number_is_news_and_the_second_is_not(self):
        self.parcel.tracking_number = ""
        self.parcel.save(update_fields=["tracking_number"])
        set_tracking(self.parcel, "AWB111", user=self.staff)
        self.assertTrue(self.raised("tracking_assigned"))
        self.assertEqual(NotificationEvent.objects.filter(
            order=self.order, event_type="tracking_assigned", channel="email").count(), 1)
        # A typo corrected is the shop fixing its records, not a second parcel.
        set_tracking(self.parcel, "AWB222", user=self.staff)
        self.assertEqual(NotificationEvent.objects.filter(
            order=self.order, event_type="tracking_assigned", channel="email").count(), 1)

    def test_the_tracking_number_reaches_the_order_for_the_old_screens(self):
        self.parcel.tracking_number = ""
        self.parcel.save(update_fields=["tracking_number"])
        set_tracking(self.parcel, "AWB333", user=self.staff)
        self.order.refresh_from_db()
        self.assertEqual(self.order.tracking_number, "AWB333")

    def test_shipped_and_delivered_still_come_from_the_order_as_before(self):
        record_event(self.parcel, Shipment.Status.SHIPPED)
        self.assertTrue(self.raised("order_shipped"))
        record_event(self.parcel, Shipment.Status.DELIVERED)
        self.assertTrue(self.raised("order_delivered"))

    def test_movement_in_transit_tells_nobody(self):
        """Every hop would be noise, and the customer did not ask for a diary."""
        record_event(self.parcel, Shipment.Status.SHIPPED)
        before = NotificationEvent.objects.count()
        record_event(self.parcel, Shipment.Status.IN_TRANSIT, note="At Chennai hub")
        self.assertEqual(NotificationEvent.objects.count(), before)

    def test_a_customer_who_declined_whatsapp_still_gets_the_email(self):
        self.order.whatsapp_opt_in = False
        self.order.save(update_fields=["whatsapp_opt_in"])
        record_event(self.parcel, Shipment.Status.SHIPPED)
        record_event(self.parcel, Shipment.Status.OUT_FOR_DELIVERY)
        self.assertTrue(self.raised("order_out_for_delivery", "email"))
        self.assertFalse(self.raised("order_out_for_delivery", "whatsapp"))

    def test_one_message_per_order_however_many_parcels_raise_it(self):
        """Two boxes out on the same van is one piece of news."""
        second = Shipment.objects.create(order=self.order, status=Shipment.Status.SHIPPED)
        record_event(self.parcel, Shipment.Status.SHIPPED)
        record_event(self.parcel, Shipment.Status.OUT_FOR_DELIVERY)
        record_event(second, Shipment.Status.OUT_FOR_DELIVERY)
        self.assertEqual(NotificationEvent.objects.filter(
            order=self.order, event_type="order_out_for_delivery", channel="email").count(), 1)

    # ---- the email itself ----

    def test_every_new_event_has_its_own_subject_and_headline(self):
        for event_type in ("tracking_assigned", "order_out_for_delivery",
                           "order_delivery_failed", "order_delayed"):
            self.assertIn(event_type, EMAIL_SUBJECTS)
            html = _order_email_html(self.order, event_type)
            self.assertNotIn("An update on your order.", html)

    def test_messages_about_a_parcel_in_motion_carry_the_tracking_number(self):
        self.order.tracking_number = "AWB999"
        self.order.save(update_fields=["tracking_number"])
        for event_type in ("order_shipped", "tracking_assigned", "order_out_for_delivery",
                           "order_delivery_failed", "order_delayed"):
            self.assertIn("AWB999", _order_email_html(self.order, event_type))
        # An order confirmation has nothing to track yet.
        self.assertNotIn("AWB999", _order_email_html(self.order, "order_placed"))

    def test_the_late_email_says_what_date_was_promised(self):
        html = _order_email_html(self.order, "order_delayed")
        self.assertIn("10 November", html)

    # ---- the delay sweep ----

    def test_the_sweep_finds_a_parcel_past_its_promise(self):
        Shipment.objects.filter(pk=self.parcel.pk).update(
            status=Shipment.Status.IN_TRANSIT,
            estimated_delivery_date=timezone.localdate() - timedelta(days=3))
        out = StringIO()
        call_command("flag_late_deliveries", stdout=out)
        self.assertIn(self.order.number, out.getvalue())
        # Reports without telling anyone unless asked.
        self.assertFalse(self.raised("order_delayed"))

        call_command("flag_late_deliveries", "--queue", stdout=StringIO())
        self.assertTrue(self.raised("order_delayed"))

    def test_the_sweep_leaves_finished_parcels_alone(self):
        for state in (Shipment.Status.DELIVERED, Shipment.Status.RETURNED,
                      Shipment.Status.FAILED):
            Shipment.objects.filter(pk=self.parcel.pk).update(
                status=state,
                estimated_delivery_date=timezone.localdate() - timedelta(days=9))
            out = StringIO()
            call_command("flag_late_deliveries", "--queue", stdout=out)
            self.assertIn("Nothing is past", out.getvalue())
        self.assertFalse(self.raised("order_delayed"))

    def test_the_sweep_ignores_a_cancelled_order(self):
        Shipment.objects.filter(pk=self.parcel.pk).update(
            status=Shipment.Status.IN_TRANSIT,
            estimated_delivery_date=timezone.localdate() - timedelta(days=5))
        Order.objects.filter(pk=self.order.pk).update(status=Order.Status.CANCELLED)
        call_command("flag_late_deliveries", "--queue", stdout=StringIO())
        self.assertFalse(self.raised("order_delayed"))

    def test_the_sweep_respects_a_grace_period(self):
        Shipment.objects.filter(pk=self.parcel.pk).update(
            status=Shipment.Status.IN_TRANSIT,
            estimated_delivery_date=timezone.localdate() - timedelta(days=2))
        out = StringIO()
        call_command("flag_late_deliveries", "--grace-days", "5", stdout=out)
        self.assertIn("Nothing is past", out.getvalue())

    def test_running_the_sweep_twice_does_not_send_twice(self):
        Shipment.objects.filter(pk=self.parcel.pk).update(
            status=Shipment.Status.IN_TRANSIT,
            estimated_delivery_date=timezone.localdate() - timedelta(days=4))
        for _ in range(3):
            call_command("flag_late_deliveries", "--queue", stdout=StringIO())
        self.assertEqual(NotificationEvent.objects.filter(
            order=self.order, event_type="order_delayed", channel="email").count(), 1)

    def test_a_parcel_can_leave_before_its_number_is_typed_in(self):
        """Physical reality: the box goes, the paperwork catches up.

        An order is not shipped without a tracking number -- that rule predates
        this module. So the parcel moves on its own and the order waits, rather
        than the whole dispatch failing because nobody had the AWB yet.
        """
        self.parcel.tracking_number = ""
        self.parcel.save(update_fields=["tracking_number"])
        Order.objects.filter(pk=self.order.pk).update(tracking_number="")

        record_event(self.parcel, Shipment.Status.SHIPPED)
        self.parcel.refresh_from_db()
        self.order.refresh_from_db()
        self.assertEqual(self.parcel.status, Shipment.Status.SHIPPED)
        self.assertEqual(self.order.status, Order.Status.PACKED)   # waiting on a number

        set_tracking(self.parcel, "AWB777", user=self.staff)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.SHIPPED)  # caught up
        self.assertTrue(self.raised("order_shipped"))
        self.assertTrue(self.raised("tracking_assigned"))
