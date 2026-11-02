import uuid
import hashlib
import hmac
import json
from unittest.mock import patch
from io import BytesIO
from tempfile import TemporaryDirectory
from datetime import datetime, timedelta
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
from .services import change_order_status, queue_notification, restock_return, status_route
from .staff_auth import STAFF_SESSION_MINUTES
from .subcategories import seed_existing_subcategories
from .permissions import ALL_PERMISSIONS, ROLES
from .models import Category, Coupon, Customer, HomeBanner, ShippingWeightRate, NotificationEvent, Order, Product, ReturnRequest, StaffProfile, StockMovement, StoreSettings, Variant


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
            checkout_enabled=True, manual_payment_enabled=True, tax_policy_confirmed=True,
            standard_shipping_fee_paise=9900))
        self.payload = {"items": [{"productId": "linen-shirt", "option": "M", "quantity": 2}], "pincode": "600001", "name": "Asha", "phone": "9876543210", "address": "12 Main Street", "city": "Chennai", "state": "Tamil Nadu", "payment_method": "manual", "whatsapp_opt_in": True}
        # Ordering needs a signed-in customer, so that is the resting state here.
        # The test that covers the gate signs out first.
        self.customer = self._sign_in()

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
        settings = StoreSettings.current()
        settings.free_shipping_threshold_paise = 100000
        settings.save()
        standard = self.client.post("/api/v1/checkout/quote/", {"items": [{"productId": "linen-shirt", "option": "M", "quantity": 1}], "pincode": "600001"}, format="json")
        self.assertEqual(standard.data["shipping_paise"], 0)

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
        # Reading settings is allowed, because the rates live on that record.
        self.assertEqual(self.client.get("/api/v1/staff/settings/").status_code, 200)
        allowed = self.client.patch("/api/v1/staff/settings/", {"standard_shipping_fee_paise": 7900}, format="json")
        self.assertEqual(allowed.status_code, 200, allowed.data)
        self.assertEqual(StoreSettings.current().standard_shipping_fee_paise, 7900)
        # Anything beyond the rates needs the settings permission.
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

    def test_shipping_rate_follows_delivery_state(self):
        items = [{"productId": "linen-shirt", "option": "M", "quantity": 1}]
        settings = StoreSettings.current()
        settings.standard_shipping_fee_paise = 9900
        settings.home_state = "Tamil Nadu"
        settings.home_state_shipping_fee_paise = None
        settings.save()

        def shipping(state):
            # The bag quotes on the state alone; it never asks for a PIN.
            response = self.client.post("/api/v1/checkout/quote/", {"items": items, "state": state}, format="json")
            self.assertEqual(response.status_code, 200, response.data)
            return response.data["shipping_paise"]

        # An unset home-state rate keeps every state on the rest-of-India rate.
        self.assertEqual(shipping("Tamil Nadu"), 9900)

        settings.home_state_shipping_fee_paise = 4900
        settings.save()
        self.assertEqual(shipping("Tamil Nadu"), 4900)
        self.assertEqual(shipping("tamilnadu"), 4900)
        self.assertEqual(shipping("TAMIL  NADU"), 4900)
        self.assertEqual(shipping("Kerala"), 9900)
        # A quote taken before the state is chosen must not under-charge.
        self.assertEqual(shipping(""), 9900)

        # An explicit zero is a deliberate free home-state rate, not an unset one.
        settings.home_state_shipping_fee_paise = 0
        settings.save()
        self.assertEqual(shipping("Tamil Nadu"), 0)
        self.assertEqual(shipping("Kerala"), 9900)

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

    def test_weight_bands_price_their_own_category(self):
        """Filament is bought by the kilogram, so its delivery is priced by weight.

        Pins the two rules that decide what a customer is charged: a band is fed by
        its own category's weight, not the whole cart, and a weight no band covers
        falls back to the flat rate instead of shipping free.
        """
        filament = Category.objects.create(name="Filament", slug="filament")
        spool = Product.objects.create(slug="pla-black", name="PLA Black", category="Filament",
                                       category_ref=filament, status="active")
        Variant.objects.create(product=spool, sku="TX-PLA-BLK", price_paise=129900,
                               stock_on_hand=20, weight_grams=1000)
        ShippingWeightRate.objects.create(category=filament, min_grams=0, max_grams=2000, standard_fee_paise=5900)
        ShippingWeightRate.objects.create(category=filament, min_grams=2000, max_grams=6000, standard_fee_paise=11900)

        def ship(quantity):
            response = self.client.post("/api/v1/checkout/quote/", {
                "items": [{"productId": "pla-black", "option": "TX-PLA-BLK", "quantity": quantity}],
                "pincode": "110001", "state": "Delhi",
            }, format="json")
            self.assertEqual(response.status_code, 200, response.data)
            return response.data["shipping_paise"]

        self.assertEqual(ship(1), 5900)    # 1 kg, first band
        self.assertEqual(ship(2), 11900)   # 2 kg, second band: the boundary is exclusive below
        self.assertEqual(ship(5), 11900)   # 5 kg, still the second band
        # 7 kg is past every band, so the flat store rate applies rather than nothing.
        self.assertEqual(ship(7), 9900)

    def test_weight_priced_category_does_not_drag_in_the_rest_of_the_cart(self):
        """A spool is not dearer to post because a shirt is in the basket too."""
        filament = Category.objects.create(name="Filament", slug="filament")
        spool = Product.objects.create(slug="pla-white", name="PLA White", category="Filament",
                                       category_ref=filament, status="active")
        Variant.objects.create(product=spool, sku="TX-PLA-WHT", price_paise=129900,
                               stock_on_hand=20, weight_grams=1000)
        ShippingWeightRate.objects.create(category=filament, min_grams=0, max_grams=2000, standard_fee_paise=5900)
        # The shirt weighs nothing and has no bands, so it contributes the flat rate.
        response = self.client.post("/api/v1/checkout/quote/", {
            "items": [{"productId": "pla-white", "option": "TX-PLA-WHT", "quantity": 1},
                      {"productId": "linen-shirt", "option": "M", "quantity": 1}],
            "pincode": "110001", "state": "Delhi",
        }, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        # Dearest applicable rate carries the order: the flat 9900 beats the band's 5900.
        self.assertEqual(response.data["shipping_paise"], 9900)

    def test_overlapping_weight_bands_are_refused(self):
        """Two bands claiming one weight would make the price depend on row order."""
        filament = Category.objects.create(name="Filament", slug="filament")
        staff = get_user_model().objects.create_user("rates_staff", password="secret", is_staff=True, is_superuser=True)
        self.client.force_authenticate(staff)
        first = self.client.post("/api/v1/staff/weight-rates/", {
            "category": filament.id, "min_grams": 0, "max_grams": 2000, "standard_fee_paise": 5900}, format="json")
        self.assertEqual(first.status_code, 201, first.data)
        clash = self.client.post("/api/v1/staff/weight-rates/", {
            "category": filament.id, "min_grams": 1000, "max_grams": 3000, "standard_fee_paise": 9900}, format="json")
        self.assertEqual(clash.status_code, 400)
        inverted = self.client.post("/api/v1/staff/weight-rates/", {
            "category": filament.id, "min_grams": 5000, "max_grams": 4000, "standard_fee_paise": 9900}, format="json")
        self.assertEqual(inverted.status_code, 400)
        # A band that starts where the first one ends is fine, and "and over" closes the table.
        ok = self.client.post("/api/v1/staff/weight-rates/", {
            "category": filament.id, "min_grams": 2000, "max_grams": None, "standard_fee_paise": 14900}, format="json")
        self.assertEqual(ok.status_code, 201, ok.data)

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
