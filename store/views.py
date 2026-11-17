import csv
import io
import re
import uuid
import json
import hmac
import hashlib
import os
from PIL import Image, UnidentifiedImageError

from datetime import datetime, time, timedelta
from html import escape

from django.db.models import Case, Count, F, IntegerField, Max, Min, OuterRef, Q, Subquery, Sum, Value, When
from django.db import transaction
from django.core.files.storage import default_storage
from django.db.models.functions import Coalesce, Greatest, TruncDate
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from rest_framework import generics, status, viewsets
from rest_framework.decorators import action, api_view, parser_classes, permission_classes, throttle_classes
from django.contrib.auth import get_user_model
from django.shortcuts import get_object_or_404
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.exceptions import ValidationError
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import AllowAny, IsAdminUser
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle

from .models import BlogPost, Brand, Category, ContactMessage, Coupon, FaqEntry, Customer, DeliveryEstimateRule, DeliveryHoliday, LocalDeliverySettings, PincodeServiceability, Shipment, ShippingCarrier, ShippingPackage, ShippingProfile, ShippingProfileProduct, ShippingRate, ShippingZone, StoreLocation, HomeBanner, NotificationEvent, Order, OrderItem, Product, ReturnRequest, ServicePage, StaffProfile, StockMovement, StoreSettings, Variant
from .integrations import fetch_razorpay_order, fetch_razorpay_order_payments, fetch_razorpay_payment, refund_razorpay_payment, razorpay_keys, verify_payment_signature, verify_webhook_signature
from .serializers import (AdminOrderSerializer, AdminProductSerializer,
                          AdminPincodeSerializer, AdminShippingProfileSerializer, AdminShippingRateSerializer, AdminShippingZoneSerializer,
                          AdminLocalDeliverySerializer, AdminStoreLocationSerializer,
                          AdminShippingPackageSerializer, AdminDeliveryHolidaySerializer,
                          AdminDeliveryEstimateSerializer, AdminShipmentSerializer,
                          AdminShippingCarrierSerializer,
                          AdminSettingsSerializer, AdminVariantSerializer,
                          AdminBlogPostSerializer, AdminBrandSerializer, AdminFaqSerializer, AdminCategorySerializer, AdminContactMessageSerializer, AdminCouponSerializer, AdminBannerSerializer, AdminReturnSerializer,
                          AdminServicePageSerializer, PublicServicePageSerializer,
                          PlaceOrderSerializer, PublicProductSerializer, PublicBannerSerializer, PublicBlogPostSerializer, PublicBrandSerializer, PublicFaqSerializer, PublicCategorySerializer,
                          ContactMessageSerializer, QuoteInputSerializer, StockAdjustmentSerializer)
from .permissions import ALL_PERMISSIONS, CATALOGUE, ROLES, StaffPermission, permissions_for_user, require_permission
from .customer_auth import current_customer, enforce_csrf
from .calendar import as_iso, estimate_for
from .fulfilment import (FulfilmentError, create_shipment, record_event,
                         remaining_to_ship, set_tracking)
from .services import Conflict, adjust_stock, change_order_status, mark_order_paid, place_order, quote, release_unpaid_order, queue_notification, restock_return, set_incoming, status_route


def health(request):
    return JsonResponse({"status": "ok"})


# A SKU with this many sellable units or fewer is "low stock". Stated once so the
# tile, the saved view and the row badge cannot drift apart.
LOW_STOCK_AT = 5


class ProductList(generics.ListAPIView):
    permission_classes = [AllowAny]
    serializer_class = PublicProductSerializer
    queryset = Product.objects.filter(status=Product.Status.ACTIVE, variants__is_active=True).distinct().prefetch_related("variants")

    def get_queryset(self):
        queryset = self.queryset.all()
        if category := self.request.query_params.get("category"):
            queryset = queryset.filter(category__iexact=category)
        if brand := self.request.query_params.get("brand"):
            queryset = queryset.filter(brand__iexact=brand)
        if search := self.request.query_params.get("search"):
            queryset = queryset.filter(name__icontains=search)
        return queryset


class ProductDetail(generics.RetrieveAPIView):
    permission_classes = [AllowAny]
    serializer_class = PublicProductSerializer
    lookup_field = "slug"
    queryset = ProductList.queryset


class BannerList(generics.ListAPIView):
    """Published banners for one placement.

    Three of them: the offer strip above the hero, the hero carousel itself, and
    the promotional strips that sit between the homepage sections. `?placement=`
    chooses, and an unknown value falls back to the hero rather than returning
    everything.
    """

    permission_classes = [AllowAny]
    serializer_class = PublicBannerSerializer

    def get_queryset(self):
        wanted = self.request.query_params.get("placement", HomeBanner.Placement.HERO)
        if wanted not in HomeBanner.Placement.values:
            wanted = HomeBanner.Placement.HERO
        return HomeBanner.objects.filter(is_active=True, placement=wanted)


@api_view(["GET"])
@permission_classes([AllowAny])
def public_locations(request):
    rows = StoreLocation.objects.filter(is_active=True, show_on_storefront=True)
    fields = ("id", "name", "address", "city", "state", "pincode", "contact_phone", "contact_email", "map_url")
    return Response(list(rows.values(*fields)))


class CategoryPageList(generics.ListAPIView):
    permission_classes = [AllowAny]
    serializer_class = PublicCategorySerializer
    queryset = Category.objects.filter(is_active=True).prefetch_related("products")


class CategoryPageDetail(generics.RetrieveAPIView):
    permission_classes = [AllowAny]
    serializer_class = PublicCategorySerializer
    lookup_field = "slug"
    queryset = Category.objects.filter(is_active=True).prefetch_related("products")


class FaqList(generics.ListAPIView):
    """The questions the owner has switched on, in their display order."""

    permission_classes = [AllowAny]
    serializer_class = PublicFaqSerializer
    pagination_class = None
    queryset = FaqEntry.objects.filter(is_active=True)


class BlogPostList(generics.ListAPIView):
    """Published posts, newest first. Drafts never leave the admin."""

    permission_classes = [AllowAny]
    serializer_class = PublicBlogPostSerializer
    queryset = BlogPost.objects.filter(status=BlogPost.Status.PUBLISHED)


class BlogPostDetail(generics.RetrieveAPIView):
    permission_classes = [AllowAny]
    serializer_class = PublicBlogPostSerializer
    lookup_field = "slug"
    queryset = BlogPost.objects.filter(status=BlogPost.Status.PUBLISHED)


class ServicePageList(generics.ListAPIView):
    """The published service and support pages, in menu order.

    One unpaginated response, used twice over: the header builds the Services
    and Support menus from it and the page itself reads its content out of it,
    so a visitor pays for one request rather than one per page. There are a
    handful of these pages, written by the owner, so the whole set is cheaper
    to send than a round trip per navigation.
    """

    permission_classes = [AllowAny]
    serializer_class = PublicServicePageSerializer
    pagination_class = None
    queryset = ServicePage.objects.filter(status=ServicePage.Status.PUBLISHED)


class BrandList(generics.ListAPIView):
    """The makers the storefront's brand wall is built from.

    Only brands the owner has left on the wall, so hiding one takes it off the
    homepage without touching the products filed under it.
    """

    permission_classes = [AllowAny]
    serializer_class = PublicBrandSerializer
    pagination_class = None
    queryset = Brand.objects.filter(is_active=True, show_in_wall=True)


@api_view(["POST"])
@permission_classes([AllowAny])
def checkout_quote(request):
    serializer = QuoteInputSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    priced, _ = quote(serializer.validated_data)
    return Response(priced)


@api_view(["POST"])
@permission_classes([AllowAny])
def checkout_order(request):
    # Signing in is required to buy. Checked before the payload is even read, so
    # an unauthenticated caller cannot learn anything from the validation errors.
    customer = current_customer(request)
    if customer is None:
        return Response({"detail": "Sign in with Google to place your order."},
                        status=status.HTTP_401_UNAUTHORIZED)
    if (reason := enforce_csrf(request)) is not None:
        return Response({"detail": f"CSRF check failed: {reason}"}, status=status.HTTP_403_FORBIDDEN)
    serializer = PlaceOrderSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    try:
        key = uuid.UUID(request.headers.get("Idempotency-Key", ""))
    except ValueError:
        raise ValidationError({"Idempotency-Key": "Send a UUID idempotency key."})
    order, created = place_order(serializer.validated_data, key, customer=customer)
    checkout = {}
    if order.razorpay_order_id:
        public_key, _ = razorpay_keys()
        checkout = {"razorpay_key_id": public_key, "razorpay_order_id": order.razorpay_order_id, "payment_expires_at": order.payment_expires_at}
    return Response(
        {"order_id": str(order.public_id), "number": order.number, "status": order.status,
         "payment_method": order.payment_method, "payment_status": order.payment_status, "total_paise": order.total_paise, **checkout},
        status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
    )


@api_view(["POST"])
@permission_classes([AllowAny])
def verify_razorpay_payment(request):
    provider_order_id = str(request.data.get("razorpay_order_id", ""))
    payment_id = str(request.data.get("razorpay_payment_id", ""))
    signature = str(request.data.get("razorpay_signature", ""))
    if not provider_order_id or not payment_id or not signature or not verify_payment_signature(provider_order_id, payment_id, signature):
        raise ValidationError({"payment": "Payment signature could not be verified."})
    payment = fetch_razorpay_payment(payment_id)
    order = mark_order_paid(provider_order_id, payment)
    return Response({"order_id": str(order.public_id), "number": order.number, "payment_status": order.payment_status, "total_paise": order.total_paise})


@api_view(["POST"])
@permission_classes([AllowAny])
def razorpay_webhook(request):
    if not verify_webhook_signature(request.body, request.headers.get("X-Razorpay-Signature", "")):
        raise PermissionDenied("Invalid webhook signature.")
    try:
        event = json.loads(request.body)
    except ValueError:
        raise ValidationError({"event": "Invalid JSON."})
    if event.get("event") == "payment.captured":
        payment = event.get("payload", {}).get("payment", {}).get("entity", {})
        if payment.get("order_id") and Order.objects.filter(razorpay_order_id=payment["order_id"]).exists():
            with transaction.atomic():
                order = Order.objects.select_for_update().get(razorpay_order_id=payment["order_id"])
                if order.status == Order.Status.CANCELLED:
                    if (payment.get("status") != "captured" or payment.get("amount") != order.total_paise
                            or payment.get("currency") != "INR" or not payment.get("id")):
                        raise ValidationError({"payment": "Late payment details do not match the order."})
                    if order.late_refund_id and order.razorpay_payment_id != payment["id"]:
                        raise ValidationError({"payment": "A second late payment needs manual review."})
                    if not order.late_refund_id:
                        result = refund_razorpay_payment(payment["id"], order.total_paise, f"late-{order.id}")
                        order.razorpay_payment_id = payment["id"]
                        order.late_refund_id = result["id"]
                        order.payment_status = Order.PaymentStatus.REFUNDED if result.get("status") == "processed" else Order.PaymentStatus.PAID
                        order.staff_note = "Late payment captured after stock release; Razorpay refund requested. Review provider status."
                        order.save(update_fields=["razorpay_payment_id", "late_refund_id", "payment_status", "staff_note", "updated_at"])
                else:
                    mark_order_paid(payment["order_id"], payment)
    if event.get("event") == "refund.processed":
        refund = event.get("payload", {}).get("refund", {}).get("entity", {})
        item = ReturnRequest.objects.select_related("order").filter(razorpay_refund_id=refund.get("id", "")).first()
        if item and refund.get("status") == "processed" and refund.get("amount") == item.order.total_paise:
            item.refund_status = "processed"
            item.status = ReturnRequest.Status.REFUNDED
            item.save(update_fields=["refund_status", "status", "updated_at"])
            item.order.payment_status = Order.PaymentStatus.REFUNDED
            item.order.status = Order.Status.REFUNDED
            item.order.save(update_fields=["payment_status", "status", "updated_at"])
            queue_notification(item.order, "refund_processed")
        late_order = Order.objects.filter(late_refund_id=refund["id"], status=Order.Status.CANCELLED).first() if refund.get("id") else None
        if late_order and refund.get("status") == "processed" and refund.get("amount") == late_order.total_paise:
            late_order.payment_status = Order.PaymentStatus.REFUNDED
            late_order.staff_note = "Late payment was refunded after the unpaid order was closed."
            late_order.save(update_fields=["payment_status", "staff_note", "updated_at"])
            queue_notification(late_order, "refund_processed")
    return Response({"received": True})


class GuestOrderThrottle(AnonRateThrottle):
    rate = "30/hour"


class ContactThrottle(AnonRateThrottle):
    """A contact form is the one endpoint on this site a stranger can write to,
    so it gets a budget of its own rather than sharing the anonymous one."""

    scope = "contact"
    rate = "10/hour"


@api_view(["GET"])
@permission_classes([IsAdminUser])
@require_permission("reports.view")
def shipping_report(request):
    """What delivery cost, what it earned, and how long it took.

    Two different populations, counted separately on purpose:

    * **Parcels** are counted by when they were packed, because that is when the
      work happened and what a warehouse week is measured by.
    * **Money** is counted on *paid* orders placed in the window, because an
      unpaid order has collected nothing and counting it would flatter the
      figure.

    Neither average invents data. Delivery time is measured only over parcels
    that actually arrived and carry both timestamps, and carrier cost only over
    parcels whose bill has been entered -- both report how many they covered, so
    a figure resting on three parcels cannot be mistaken for the month.
    """
    today = timezone.localdate()
    try:
        start = (datetime.strptime(request.query_params["from"], "%Y-%m-%d").date()
                 if request.query_params.get("from") else today - timedelta(days=29))
        end = (datetime.strptime(request.query_params["to"], "%Y-%m-%d").date()
               if request.query_params.get("to") else today)
    except ValueError:
        raise ValidationError({"from": "Use dates written as YYYY-MM-DD."})
    if end < start:
        raise ValidationError({"to": "The end of the range cannot be before its start."})
    if (end - start).days > 366:
        raise ValidationError({"from": "Ask for a year at a time or less."})

    # Inclusive of both ends, in the shop's own timezone.
    window = (timezone.make_aware(datetime.combine(start, time.min)),
              timezone.make_aware(datetime.combine(end, time.max)))

    parcels = Shipment.objects.filter(created_at__range=window)
    carrier = request.query_params.get("carrier")
    if carrier and carrier.isdigit():
        parcels = parcels.filter(carrier_id=int(carrier))
    zone = (request.query_params.get("zone") or "").strip()
    if zone:
        parcels = parcels.filter(order__shipping_zone_name=zone)
    wanted = request.query_params.get("status")
    if wanted in dict(Shipment.Status.choices):
        parcels = parcels.filter(status=wanted)

    counts = {row["status"]: row["n"] for row in
              parcels.values("status").annotate(n=Count("id"))}
    in_flight = sum(counts.get(state, 0) for state in Shipment.IN_FLIGHT)

    # Only parcels that genuinely arrived, and only where both ends are known.
    arrived = parcels.filter(status=Shipment.Status.DELIVERED,
                             dispatched_at__isnull=False, delivered_at__isnull=False)
    spans = [(row.delivered_at - row.dispatched_at).total_seconds() / 86400
             for row in arrived.only("dispatched_at", "delivered_at")]
    average_days = round(sum(spans) / len(spans), 1) if spans else None

    billed = parcels.filter(cost_paise__isnull=False)
    carrier_cost = billed.aggregate(total=Sum("cost_paise"))["total"] or 0

    # Money is the customer's side, so it follows paid orders, not parcels.
    paid = Order.objects.filter(created_at__range=window,
                                payment_status=Order.PaymentStatus.PAID)
    if zone:
        paid = paid.filter(shipping_zone_name=zone)
    collected = paid.aggregate(total=Sum("shipping_paise"))["total"] or 0

    by_carrier = [
        {"carrier": row["carrier_name"] or "Not recorded", "parcels": row["n"],
         "cost_paise": row["cost"] or 0}
        for row in parcels.values("carrier_name")
                          .annotate(n=Count("id"), cost=Sum("cost_paise"))
                          .order_by("-n")
    ]
    by_zone = [
        {"zone": row["order__shipping_zone_name"] or "Not recorded", "parcels": row["n"]}
        for row in parcels.values("order__shipping_zone_name")
                          .annotate(n=Count("id")).order_by("-n")
    ]

    return Response({
        "range": {"from": start.isoformat(), "to": end.isoformat()},
        "shipments": {
            "total": parcels.count(),
            "pending": counts.get(Shipment.Status.PENDING, 0) + counts.get(Shipment.Status.READY, 0),
            "in_flight": in_flight,
            "delivered": counts.get(Shipment.Status.DELIVERED, 0),
            "failed": counts.get(Shipment.Status.FAILED, 0),
            "returned": counts.get(Shipment.Status.RETURNED, 0),
        },
        "delivery_time": {
            # Elapsed days, not working days: this is what the customer waited.
            "average_days": average_days,
            "measured_over": len(spans),
        },
        "money": {
            "collected_paise": collected,
            "collected_over_orders": paid.count(),
            "carrier_cost_paise": carrier_cost,
            "cost_known_for": billed.count(),
            # Only meaningful while every parcel's bill is in, so the count
            # above travels with it rather than being left to be assumed.
            "margin_paise": collected - carrier_cost,
        },
        "by_carrier": by_carrier,
        "by_zone": by_zone,
    })


@api_view(["GET"])
@permission_classes([AllowAny])
def pincode_serviceability(request):
    """Whether the shop delivers to a pincode, for the storefront to ask before checkout.

    Silent about everything except delivery. A shopper typing a pincode has no
    business learning which zone it sits in, what the shop normally charges, or
    how the table is organised, so the answer carries only what they asked.

    An unlisted pincode is serviceable. The table holds exceptions, not a
    whitelist: a shop that has entered nothing still delivers everywhere its
    zones reach, which is how this behaves before any row exists.
    """
    code = (request.query_params.get("pincode") or "").strip()
    if not re.fullmatch(r"[0-9]{6}", code):
        return Response({"pincode": code, "valid": False,
                         "detail": "Enter a six-digit pincode."}, status=400)
    row = PincodeServiceability.objects.filter(pincode=code).first()
    if row is None:
        return Response({"pincode": code, "valid": True, "serviceable": True,
                         "city": "", "state": "", "estimated_days": None})
    return Response({
        "pincode": code,
        "valid": True,
        "serviceable": row.serviceable,
        "city": row.city,
        "state": row.state,
        "estimated_days": row.estimated_days if row.serviceable else None,
        "detail": row.note if not row.serviceable else "",
    })


@api_view(["POST"])
@permission_classes([AllowAny])
@throttle_classes([ContactThrottle])
def contact_message(request):
    """Take an enquiry from the contact page.

    The reply is the shop writing back, so nothing is promised here beyond
    having received it: the response says it was recorded, and the admin's
    Enquiries screen is where it is answered from.
    """
    serializer = ContactMessageSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    serializer.save()
    return Response({"received": True}, status=201)


@api_view(["GET"])
@permission_classes([AllowAny])
def store_policies(request):
    """The policy text and contact details the storefront footer links to.

    Deliberately narrow: only what a shopper is entitled to read. The staff
    settings endpoint carries operational flags that must not be public.
    """
    settings = StoreSettings.current()
    return Response({
        "store_name": settings.store_name,
        "favicon_url": settings.favicon_url,
        "contact_email": settings.contact_email,
        "contact_phone": settings.contact_phone,
        # Falls back to the published number, so turning the button on is one
        # field rather than two for a shop that answers chat on the same line.
        "whatsapp_number": settings.whatsapp_number or settings.contact_phone,
        "whatsapp_message": settings.whatsapp_message,
        "map_url": settings.map_url,
        "gst_number": settings.gst_number,
        "privacy_policy": settings.privacy_policy,
        "terms": settings.terms,
        "footer_tagline": settings.footer_tagline,
        "store_address": settings.store_address,
        "footer_payment_note": settings.footer_payment_note,
        "faq_eyebrow": settings.faq_eyebrow,
        "faq_heading": settings.faq_heading,
        "faq_intro": settings.faq_intro,
        "faq_button_label": settings.faq_button_label,
        "faq_button_url": settings.faq_button_url,
        "blog_eyebrow": settings.blog_eyebrow,
        "blog_heading": settings.blog_heading,
        "blog_intro": settings.blog_intro,
        "blog_hero_url": settings.blog_hero_url,
        "return_policy": settings.return_policy,
        "shipping_policy": settings.shipping_policy,
    })


def customer_order_shape(order, return_request=None):
    """One order, as a customer is allowed to see it.

    Deliberately excludes staff notes, provider references and courier tracking
    details from the customer's order history.
    """
    if return_request is None:
        return_request = ReturnRequest.objects.filter(order=order).first()
    return {
        "number": order.number,
        "created_at": order.created_at,
        "status": order.status,
        "payment_method": order.payment_method,
        "payment_status": order.payment_status,
        "total_paise": order.total_paise,
        "shipping_paise": order.shipping_paise,
        "city": order.city,
        "state": order.state,
        "pincode": order.pincode,
        "items": [{"name": item.name, "option_one": item.option_one, "option_two": item.option_two,
                   "quantity": item.quantity, "line_total_paise": item.line_total_paise}
                  for item in order.items.all()],
        "return_status": return_request.status if return_request else None,
        "refund_status": return_request.refund_status if return_request else None,
    }


@api_view(["GET"])
@permission_classes([AllowAny])
def account_orders(request):
    """The signed-in customer's own orders, newest first.

    Scoped to `customer=`, never to the email or the mobile: matching on either
    would hand somebody another person's order the moment a number was reused or
    a Google address changed hands. Orders placed before sign-in existed have no
    customer and so appear to nobody here; customers can ask support about them.
    """
    customer = current_customer(request)
    if customer is None:
        return Response({"detail": "Sign in to see your orders."}, status=status.HTTP_401_UNAUTHORIZED)
    orders = (Order.objects.filter(customer=customer)
              .prefetch_related("items", "return_request")
              .order_by("-created_at", "-id")[:100])
    returns = {r.order_id: r for r in ReturnRequest.objects.filter(order__customer=customer)}
    return Response([customer_order_shape(order, returns.get(order.id)) for order in orders])


@api_view(["POST"])
@permission_classes([AllowAny])
@throttle_classes([GuestOrderThrottle])
def request_return(request):
    number = str(request.data.get("order_number", "")).strip().upper()
    mobile = str(request.data.get("mobile", "")).strip()
    reason = str(request.data.get("reason", "")).strip()
    if not reason or len(reason) > 1000:
        raise ValidationError({"reason": "Enter a reason of up to 1,000 characters."})
    order = Order.objects.filter(number=number, mobile=mobile, status=Order.Status.DELIVERED).first()
    if not order:
        raise ValidationError({"order": "A delivered order with these details was not found."})
    item, created = ReturnRequest.objects.get_or_create(order=order, defaults={"reason": reason})
    return Response({"request_id": item.id, "status": item.status}, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


@api_view(["POST"])
@permission_classes([AllowAny])
@throttle_classes([GuestOrderThrottle])
def return_status(request):
    item = ReturnRequest.objects.filter(order__number=str(request.data.get("order_number", "")).strip().upper(), order__mobile=str(request.data.get("mobile", "")).strip()).first()
    if not item:
        raise ValidationError({"order": "No return request was found for these details."})
    return Response({"request_id": item.id, "status": item.status, "refund_status": item.refund_status})


@api_view(["GET", "POST"])
@permission_classes([AllowAny])
def whatsapp_webhook(request):
    if request.method == "GET":
        token = os.getenv("WHATSAPP_VERIFY_TOKEN", "")
        if (not token or request.query_params.get("hub.mode") != "subscribe"
                or not hmac.compare_digest(token, request.query_params.get("hub.verify_token", ""))):
            raise PermissionDenied("Invalid WhatsApp verification token.")
        return HttpResponse(request.query_params.get("hub.challenge", ""), content_type="text/plain")
    secret = os.getenv("WHATSAPP_APP_SECRET", "")
    signature = request.headers.get("X-Hub-Signature-256", "")
    if not secret or not signature.startswith("sha256="):
        raise PermissionDenied("Missing WhatsApp webhook signature.")
    expected = "sha256=" + hmac.new(secret.encode(), request.body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        raise PermissionDenied("Invalid WhatsApp webhook signature.")
    try:
        data = json.loads(request.body)
    except ValueError:
        raise ValidationError({"body": "Invalid JSON."})
    if data.get("object") != "whatsapp_business_account":
        return Response({"received": True})
    priority = {"submitted": 0, "sent": 1, "delivered": 2, "read": 3}
    for entry in data.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            for incoming in value.get("messages", []):
                if str(incoming.get("text", {}).get("body", "")).strip().upper() in {"STOP", "UNSUBSCRIBE"}:
                    mobile = str(incoming.get("from", ""))
                    if mobile.startswith("91") and len(mobile) == 12 and mobile.isdigit():
                        orders = Order.objects.filter(mobile=mobile[2:])
                        orders.update(whatsapp_opt_in=False)
                        NotificationEvent.objects.filter(order__in=orders, channel="whatsapp", status="pending").update(status="suppressed")
            for state in value.get("statuses", []):
                new_status = state.get("status")
                event = NotificationEvent.objects.filter(provider_reference=state.get("id", "")).exclude(provider_reference="").first()
                if not event or new_status not in {"sent", "delivered", "read", "failed"}:
                    continue
                if new_status == "failed":
                    if event.status not in {"delivered", "read"}:
                        event.status = "failed"
                        event.error = str(state.get("errors", ""))[:500]
                elif priority.get(new_status, 0) > priority.get(event.status, 0):
                    event.status = new_status
                event.save(update_fields=["status", "error", "updated_at"])
    return Response({"received": True})


UPLOAD_FOLDERS = {"products", "banners", "categories", "brands", "blog", "pages"}
UPLOAD_FORMATS = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp"}
MAX_UPLOAD_BYTES = 5 * 1024 * 1024
# A hero slide can be a short silent clip. Only the banner carries one, and the
# storefront picks the element to render from the file's extension, so the
# extension has to be one it recognises and has to match what is really inside.
VIDEO_FOLDERS = {"banners"}
MAX_VIDEO_BYTES = 20 * 1024 * 1024
VIDEO_SIGNATURES = {
    "mp4": [(4, b"ftyp")],
    "m4v": [(4, b"ftyp")],
    "mov": [(4, b"ftyp")],
    "webm": [(0, bytes.fromhex("1a45dfa3"))],
}
# Anyone who may edit something that carries a picture may upload one.
UPLOAD_PERMISSIONS = {"products.edit", "categories.manage", "brands.manage", "content.manage", "blog.manage", "settings.manage"}


def save_uploaded_image(file, folder):
    """Validate a browsed file and store it, returning the URL to save on the record."""
    if file.size > MAX_UPLOAD_BYTES:
        raise ValidationError({"image": "Each photo must be 5 MB or smaller."})
    try:
        with Image.open(file) as image:
            image.verify()
            suffix = UPLOAD_FORMATS.get(image.format)
    except (UnidentifiedImageError, OSError, ValueError):
        suffix = None
    if not suffix:
        raise ValidationError({"image": "Use a valid JPG, PNG or WebP photo."})
    file.seek(0)
    path = default_storage.save(f"{folder}/{uuid.uuid4().hex}.{suffix}", file)
    return default_storage.url(path)


def save_uploaded_video(file, folder):
    """Validate a browsed clip and store it, returning the URL to save on the record."""
    if folder not in VIDEO_FOLDERS:
        raise ValidationError({"video": "Videos can only be used on banners."})
    if file.size > MAX_VIDEO_BYTES:
        raise ValidationError({"video": "Each video must be 20 MB or smaller."})
    suffix = (file.name.rsplit(".", 1)[-1] if "." in file.name else "").lower()
    signatures = VIDEO_SIGNATURES.get(suffix)
    if not signatures:
        raise ValidationError({"video": "Use an MP4, WebM, MOV or M4V video."})
    # The name is chosen by whoever uploads, so check the bytes agree with it
    # rather than trusting the extension or the browser's content type.
    file.seek(0)
    head = file.read(16)
    if not any(head[at:at + len(magic)] == magic for at, magic in signatures):
        raise ValidationError({"video": "That file is not the video format its name claims."})
    file.seek(0)
    path = default_storage.save(f"{folder}/{uuid.uuid4().hex}.{suffix}", file)
    return default_storage.url(path)


@api_view(["POST"])
@permission_classes([IsAdminUser])
@parser_classes([MultiPartParser, FormParser])
def staff_upload_image(request):
    """Upload one picture, or a banner clip, chosen from the staff member's computer."""
    if not (UPLOAD_PERMISSIONS & permissions_for_user(request.user)):
        raise PermissionDenied("Your account does not have permission to upload images.")
    folder = str(request.data.get("folder", "products")).strip()
    if folder not in UPLOAD_FOLDERS:
        raise ValidationError({"folder": "Unknown upload folder."})
    video = request.FILES.get("video")
    if video:
        return Response({"url": save_uploaded_video(video, folder), "kind": "video"}, status=201)
    file = request.FILES.get("image")
    if not file:
        raise ValidationError({"image": "Choose a photo to upload."})
    return Response({"url": save_uploaded_image(file, folder), "kind": "image"}, status=201)


class StaffModelViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAdminUser]


class StaffProductViewSet(StaffModelViewSet):
    permission_classes = [StaffPermission]
    required_permission = "products.view"
    permission_map = {"list": "products.view", "retrieve": "products.view", "create": "products.edit", "update": "products.edit", "partial_update": "products.edit", "destroy": "products.delete", "upload_gallery": "products.edit"}
    queryset = Product.objects.all().prefetch_related("variants")
    serializer_class = AdminProductSerializer

    def destroy(self, request, *args, **kwargs):
        """Delete a product outright, or say plainly why it cannot go.

        Variant.product is PROTECT, so a plain delete would surface as a 500 on
        every product that has ever had a size. A product nothing has happened
        to -- one added by mistake -- should still be removable, so its own
        variants go with it when none of them carries history. Anything that
        has been sold or counted is refused and archived instead, because
        deleting it would take an order line or a stock movement with it.
        """
        product = self.get_object()
        variants = list(product.variants.all())
        sold = OrderItem.objects.filter(variant__in=variants).count()
        counted = StockMovement.objects.filter(variant__in=variants).count()
        if sold or counted:
            blockers = []
            if sold:
                blockers.append(f"{sold} order line{'s' if sold != 1 else ''}")
            if counted:
                blockers.append(f"{counted} stock movement{'s' if counted != 1 else ''}")
            raise Conflict(
                f"“{product.name}” is on {' and '.join(blockers)}, so deleting it would take that "
                "history with it. Archive it instead to take it off the storefront."
            )
        with transaction.atomic():
            for variant in variants:
                variant.delete()
            product.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=["post"], url_path="upload-gallery")
    def upload_gallery(self, request, pk=None):
        product = self.get_object()
        files = request.FILES.getlist("images")
        if not files or len(files) > 8:
            raise ValidationError({"images": "Choose between 1 and 8 product photos."})
        if len(product.gallery_urls) + len(files) > 20:
            raise ValidationError({"images": "A product can have up to 20 gallery photos."})
        urls = list(product.gallery_urls)
        for file in files:
            urls.append(save_uploaded_image(file, "products/gallery"))
        product.gallery_urls = urls
        product.save(update_fields=["gallery_urls", "updated_at"])
        return Response(self.get_serializer(product).data)

    def get_queryset(self):
        queryset = super().get_queryset()
        if self.action != "list":
            return queryset
        params = self.request.query_params
        if term := params.get("search", "").strip():
            queryset = queryset.filter(Q(name__icontains=term) | Q(slug__icontains=term) | Q(brand__icontains=term) | Q(category__icontains=term) | Q(variants__sku__icontains=term)).distinct()
        if product_status := params.get("status", "").strip():
            if product_status not in Product.Status.values:
                raise ValidationError({"status": "Invalid product status filter."})
            queryset = queryset.filter(status=product_status)
        if category := params.get("category", "").strip():
            queryset = queryset.filter(category__iexact=category)
        return queryset

    def perform_destroy(self, instance):
        # Preserve existing order and stock history when a product is removed from sale.
        instance.status = Product.Status.ARCHIVED
        instance.save(update_fields=["status", "updated_at"])


class StaffVariantViewSet(StaffModelViewSet):
    permission_classes = [StaffPermission]
    required_permission = "products.view"
    permission_map = {"list": "products.view", "retrieve": "products.view", "create": "products.edit", "update": "products.edit", "partial_update": "products.edit", "destroy": "products.edit", "adjust": "inventory.adjust"}

    def destroy(self, request, *args, **kwargs):
        """Refuse politely rather than raising ProtectedError.

        OrderItem.variant and StockMovement.variant are both PROTECT, so a
        variant that has been sold or counted cannot go without taking the
        record with it. Deactivating it takes it off sale and keeps both.
        """
        variant = self.get_object()
        sold = OrderItem.objects.filter(variant=variant).count()
        counted = StockMovement.objects.filter(variant=variant).count()
        if sold or counted:
            blockers = []
            if sold:
                blockers.append(f"{sold} order line{'s' if sold != 1 else ''}")
            if counted:
                blockers.append(f"{counted} stock movement{'s' if counted != 1 else ''}")
            raise Conflict(
                f"“{variant.sku}” is on {' and '.join(blockers)}. "
                "Switch it off instead of deleting it, so the record stays."
            )
        return super().destroy(request, *args, **kwargs)
    # `committed_units` is annotated rather than read per row: the inventory
    # screen lists 120 variants a page, and the property would run a query each.
    # `available_units` is annotated too so the stock filters below can sort and
    # filter on it in SQL instead of in Python across the whole table.
    queryset = Variant.objects.all().select_related("product").annotate(
        committed_units=Coalesce(Variant.committed_subquery(), Value(0)),
    ).annotate(
        available_units=Greatest(F("stock_on_hand") - F("committed_units") - F("unavailable"), Value(0)),
    )
    serializer_class = AdminVariantSerializer

    def get_queryset(self):
        queryset = super().get_queryset()
        if self.action != "list":
            return queryset
        params = self.request.query_params
        if term := params.get("search", "").strip():
            queryset = queryset.filter(Q(sku__icontains=term) | Q(product__name__icontains=term) | Q(product__brand__icontains=term) | Q(option_one__icontains=term) | Q(product__category__icontains=term))
        if stock := params.get("stock", "").strip():
            # The views read availability, which is what "can I sell this" means.
            # Filtering on hand would call a variant stocked while every unit of
            # it was already committed to an order.
            if stock == "low":
                queryset = queryset.filter(is_active=True, available_units__gt=0, available_units__lte=LOW_STOCK_AT)
            elif stock == "out":
                queryset = queryset.filter(is_active=True, available_units=0)
            elif stock == "committed":
                queryset = queryset.filter(committed_units__gt=0)
            elif stock == "incoming":
                queryset = queryset.filter(incoming__gt=0)
            elif stock == "unavailable":
                queryset = queryset.filter(unavailable__gt=0)
            elif stock != "all":
                raise ValidationError({"stock": "Choose all, low, out, committed, incoming or unavailable."})
        if category := params.get("category", "").strip():
            queryset = queryset.filter(product__category__iexact=category)
        return queryset

    @action(detail=True, methods=["post"])
    def adjust(self, request, pk=None):
        serializer = StockAdjustmentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        variant = adjust_stock(pk, actor=request.user, **serializer.validated_data)
        return Response(self.get_serializer(self.get_queryset().get(pk=variant.pk)).data)

    @action(detail=True, methods=["post"], url_path="incoming")
    def incoming(self, request, pk=None):
        """Record what is expected from a supplier."""
        units = request.data.get("units")
        if not isinstance(units, int) or isinstance(units, bool) or units < 0:
            raise ValidationError({"units": "Enter a whole number of units, zero or more."})
        variant = set_incoming(pk, units, str(request.data.get("note", ""))[:250], request.user)
        return Response(self.get_serializer(self.get_queryset().get(pk=variant.pk)).data)


class StaffEnquiryViewSet(StaffModelViewSet):
    """Contact enquiries, and what the shop did about each one.

    No `create`: an enquiry exists because somebody sent it. Staff move its
    status and add a note; the message itself is read-only on the serializer.
    """

    http_method_names = ["get", "patch", "delete", "head", "options"]
    permission_classes = [StaffPermission]
    required_permission = "enquiries.manage"
    permission_map = {"list": "enquiries.manage", "retrieve": "enquiries.manage",
                      "partial_update": "enquiries.manage", "destroy": "enquiries.manage"}
    queryset = ContactMessage.objects.all()
    serializer_class = AdminContactMessageSerializer


FAQ_SECTION_FIELDS = ("faq_eyebrow", "faq_heading", "faq_intro", "faq_button_label", "faq_button_url")
BLOG_SECTION_FIELDS = ("blog_eyebrow", "blog_heading", "blog_intro", "blog_hero_url")


@api_view(["GET", "PATCH"])
@permission_classes([IsAdminUser])
@require_permission("content.manage")
def faq_section(request):
    """The wording around the homepage FAQ list.

    It lives on StoreSettings with everything else the storefront reads, but
    it is edited beside the questions rather than under Settings, so it has an
    endpoint carrying the same permission as the questions. Whoever may write
    an answer may write the heading above it.
    """
    return _section_fields(request, FAQ_SECTION_FIELDS)


@api_view(["GET", "PATCH"])
@permission_classes([IsAdminUser])
@require_permission("blog.manage")
def blog_section(request):
    """The wording and headline picture on the blog index, edited beside the
    posts for the same reason, and behind the blog's own permission."""
    return _section_fields(request, BLOG_SECTION_FIELDS)


def _section_fields(request, fields):
    """Read or write one group of storefront wording on the settings row."""
    settings_row = StoreSettings.current()
    if request.method == "PATCH":
        for field in fields:
            if field in request.data:
                setattr(settings_row, field, str(request.data[field]).strip())
        settings_row.save(update_fields=list(fields))
    return Response({field: getattr(settings_row, field) for field in fields})


class StaffFaqViewSet(StaffModelViewSet):
    permission_classes = [StaffPermission]
    required_permission = "content.manage"
    permission_map = {key: "content.manage" for key in
                      ("list", "retrieve", "create", "update", "partial_update", "destroy")}
    queryset = FaqEntry.objects.all()
    serializer_class = AdminFaqSerializer


class StaffBlogViewSet(StaffModelViewSet):
    permission_classes = [StaffPermission]
    required_permission = "blog.manage"
    permission_map = {"list": "blog.manage", "retrieve": "blog.manage", "create": "blog.manage",
                      "update": "blog.manage", "partial_update": "blog.manage", "destroy": "blog.manage"}
    queryset = BlogPost.objects.all()
    serializer_class = AdminBlogPostSerializer


class StaffServicePageViewSet(StaffModelViewSet):
    """The service and support pages, drafts included.

    Guarded by content.manage, the same permission that covers the homepage
    banners and the category landing pages: this is the same job, on the same
    screen group.
    """

    permission_classes = [StaffPermission]
    required_permission = "content.manage"
    permission_map = {"list": "content.manage", "retrieve": "content.manage", "create": "content.manage",
                      "update": "content.manage", "partial_update": "content.manage", "destroy": "content.manage"}
    queryset = ServicePage.objects.all()
    serializer_class = AdminServicePageSerializer


class StaffBrandViewSet(StaffModelViewSet):
    permission_classes = [StaffPermission]
    required_permission = "products.view"
    permission_map = {"list": "products.view", "retrieve": "products.view", "create": "brands.manage", "update": "brands.manage", "partial_update": "brands.manage", "destroy": "brands.manage"}
    # The count the admin list shows, and the figure `destroy` below refuses on,
    # so what the table reports and what blocks a delete agree.
    # `annotate` with an aggregate drops Meta.ordering, which leaves the list
    # paginating over an unordered queryset — rows can repeat or go missing
    # between pages. The order is restated here rather than relied upon.
    queryset = Brand.objects.all().annotate(
        product_count=Count("products", distinct=True),
    ).order_by("sort_order", "name")
    serializer_class = AdminBrandSerializer

    def destroy(self, request, *args, **kwargs):
        """Refuse politely instead of raising ProtectedError.

        Product.brand_ref is PROTECT, so deleting a maker that still has stock
        filed under it would surface as a 500. Staff get a message naming what
        points at it, and nothing is cascaded away behind them.
        """
        brand = self.get_object()
        products = Product.objects.filter(brand_ref=brand).count()
        if products:
            raise Conflict(
                f"“{brand.name}” still holds {products} product{'s' if products != 1 else ''}. "
                "Move them to another brand first, or switch this one off instead of deleting it."
            )
        return super().destroy(request, *args, **kwargs)


class StaffCategoryViewSet(StaffModelViewSet):
    permission_classes = [StaffPermission]
    required_permission = "products.view"
    permission_map = {"list": "products.view", "retrieve": "products.view", "create": "categories.manage", "update": "categories.manage", "partial_update": "categories.manage", "destroy": "categories.manage"}
    # The counts the admin list shows, and the same two figures `destroy` below
    # refuses on, so what the table reports and what blocks a delete agree.
    brand_products = Product.objects.filter(
        category_ref_id=OuterRef("parent_id"), brand=OuterRef("brand_filter")
    ).order_by().values("category_ref_id").annotate(total=Count("pk")).values("total")[:1]
    queryset = Category.objects.all().annotate(
        direct_product_count=Count("products", distinct=True),
        child_count=Count("children", distinct=True),
    ).annotate(
        product_count=Case(
            When(brand_filter="", then=F("direct_product_count")),
            default=F("direct_product_count") + Coalesce(Subquery(brand_products), Value(0)),
            output_field=IntegerField(),
        ),
    ).order_by("sort_order", "name")
    serializer_class = AdminCategorySerializer

    def destroy(self, request, *args, **kwargs):
        """Refuse politely instead of raising ProtectedError.

        Product.category_ref and Category.parent are both PROTECT, so deleting a
        category that is still in use would surface as a 500. Staff get a message
        naming what still points at it, and nothing is cascaded away behind them.
        """
        category = self.get_object()
        products = Product.objects.filter(category_ref=category).count()
        children = Category.objects.filter(parent=category).count()
        if products or children:
            blockers = []
            if products:
                blockers.append(f"{products} product{'s' if products != 1 else ''}")
            if children:
                blockers.append(f"{children} sub-categor{'ies' if children != 1 else 'y'}")
            raise Conflict(
                f"“{category.name}” still holds {' and '.join(blockers)}. "
                "Move or delete them first, or switch the page off instead of deleting it."
            )
        return super().destroy(request, *args, **kwargs)


class StaffCouponViewSet(StaffModelViewSet):
    permission_classes = [StaffPermission]
    required_permission = "discounts.manage"
    permission_map = {"list": "discounts.manage", "retrieve": "discounts.manage", "create": "discounts.manage", "update": "discounts.manage", "partial_update": "discounts.manage", "destroy": "discounts.manage"}
    queryset = Coupon.objects.all()
    serializer_class = AdminCouponSerializer

    @action(detail=True, methods=["post"])
    def preview(self, request, pk=None):
        coupon = self.get_object()
        serializer = QuoteInputSerializer(data={**request.data, "coupon_code": coupon.code})
        serializer.is_valid(raise_exception=True)
        priced, _ = quote(serializer.validated_data)
        return Response(priced)


class StaffShippingProfileViewSet(StaffModelViewSet):
    """Delivery rule sets, managed from Shipping and delivery."""

    permission_classes = [StaffPermission]
    required_permission = "shipping.rates"
    permission_map = {key: "shipping.rates" for key in
                      ("list", "retrieve", "create", "update", "partial_update", "destroy", "products", "assign")}
    queryset = ShippingProfile.objects.all().prefetch_related("zones", "assignments")
    serializer_class = AdminShippingProfileSerializer

    def destroy(self, request, *args, **kwargs):
        """The default profile stays, because everything unassigned lives in it."""
        profile = self.get_object()
        if profile.is_default:
            raise ValidationError(
                {"is_default": "This is the default profile and cannot be deleted. "
                               "Make another profile the default first."}
            )
        return super().destroy(request, *args, **kwargs)

    @action(detail=True, methods=["get"])
    def products(self, request, pk=None):
        """The products filed under this profile.

        The default profile answers with what it actually governs: everything
        nobody else has claimed. Those products have no row of their own, so
        they are read as the complement rather than listed from the table.
        """
        profile = self.get_object()
        if profile.is_default:
            rows = Product.objects.filter(shipping_assignment__isnull=True)
        else:
            rows = Product.objects.filter(shipping_assignment__profile=profile)
        rows = rows.order_by("name")
        search = (request.query_params.get("search") or "").strip()
        if search:
            rows = rows.filter(Q(name__icontains=search) | Q(slug__icontains=search))
        return Response({"count": rows.count(), "results": [
            {"id": p.id, "slug": p.slug, "name": p.name, "category": p.category}
            for p in rows[:200]
        ]})

    @action(detail=True, methods=["post"], url_path="assign")
    @transaction.atomic
    def assign(self, request, pk=None):
        """Move products into this profile, or back to the default.

        Moving to the default deletes the row rather than writing one, so the
        table only ever holds the exceptions. A product already somewhere else
        is moved, not refused: the assignment is one-to-one, and the owner
        picking a new home for it is them saying where it belongs now.
        """
        profile = self.get_object()
        ids = request.data.get("product_ids")
        if not isinstance(ids, list) or not ids:
            raise ValidationError({"product_ids": "Choose at least one product."})
        products = list(Product.objects.filter(id__in=ids))
        if len(products) != len(set(ids)):
            raise ValidationError({"product_ids": "One of those products no longer exists."})
        if profile.is_default:
            ShippingProfileProduct.objects.filter(product__in=products).delete()
            moved = len(products)
        else:
            moved = 0
            for product in products:
                ShippingProfileProduct.objects.update_or_create(
                    product=product, defaults={"profile": profile},
                )
                moved += 1
        return Response({"moved": moved, "profile": profile.name})


class StaffShippingZoneViewSet(StaffModelViewSet):
    """Where a profile delivers. Overlaps are refused by the serializer."""

    permission_classes = [StaffPermission]
    required_permission = "shipping.rates"
    permission_map = {key: "shipping.rates" for key in
                      ("list", "retrieve", "create", "update", "partial_update", "destroy")}
    queryset = ShippingZone.objects.all().select_related("profile")
    serializer_class = AdminShippingZoneSerializer

    def get_queryset(self):
        rows = super().get_queryset()
        profile = self.request.query_params.get("profile")
        if profile and profile.isdigit():
            rows = rows.filter(profile_id=int(profile))
        return rows


class StaffShippingRateViewSet(StaffModelViewSet):
    """What delivery costs inside a zone."""

    permission_classes = [StaffPermission]
    required_permission = "shipping.rates"
    permission_map = {key: "shipping.rates" for key in
                      ("list", "retrieve", "create", "update", "partial_update", "destroy")}
    queryset = ShippingRate.objects.all().select_related("zone", "category")
    serializer_class = AdminShippingRateSerializer

    def get_queryset(self):
        rows = super().get_queryset()
        zone = self.request.query_params.get("zone")
        if zone and zone.isdigit():
            rows = rows.filter(zone_id=int(zone))
        return rows


class StaffStoreLocationViewSet(StaffModelViewSet):
    """Counters and warehouses: where stock leaves from, and where it is collected."""

    permission_classes = [StaffPermission]
    required_permission = "shipping.rates"
    permission_map = {key: "shipping.rates" for key in
                      ("list", "retrieve", "create", "update", "partial_update", "destroy",
                       "local_delivery")}
    queryset = StoreLocation.objects.all().select_related("local_delivery")
    serializer_class = AdminStoreLocationSerializer

    def destroy(self, request, *args, **kwargs):
        """A location an order was collected from stays, so history keeps its place."""
        location = self.get_object()
        if location.orders.exists():
            raise ValidationError(
                {"detail": "Orders were collected from here, so this location cannot be deleted. "
                           "Switch it off instead and it stops being offered."}
            )
        return super().destroy(request, *args, **kwargs)

    @action(detail=True, methods=["get", "put", "patch"], url_path="local-delivery")
    def local_delivery(self, request, pk=None):
        """The shop's own rounds from this location, read or written in one place."""
        location = self.get_object()
        settings = getattr(location, "local_delivery", None)
        if request.method == "GET":
            if settings is None:
                return Response({"location": location.id, "is_enabled": False, "pincodes": []})
            return Response(AdminLocalDeliverySerializer(settings).data)
        serializer = AdminLocalDeliverySerializer(
            settings, data={**request.data, "location": location.id},
            partial=request.method == "PATCH" and settings is not None,
        )
        serializer.is_valid(raise_exception=True)
        serializer.save(location=location)
        return Response(serializer.data)


class StaffShippingPackageViewSet(StaffModelViewSet):
    """The boxes the shop packs into."""

    permission_classes = [StaffPermission]
    required_permission = "shipping.rates"
    permission_map = {key: "shipping.rates" for key in
                      ("list", "retrieve", "create", "update", "partial_update", "destroy")}
    queryset = ShippingPackage.objects.all()
    serializer_class = AdminShippingPackageSerializer


class StaffDeliveryHolidayViewSet(StaffModelViewSet):
    """Days nothing leaves the shop, shared by every estimate."""

    permission_classes = [StaffPermission]
    required_permission = "shipping.rates"
    permission_map = {key: "shipping.rates" for key in
                      ("list", "retrieve", "create", "update", "partial_update", "destroy")}
    queryset = DeliveryHoliday.objects.all()
    serializer_class = AdminDeliveryHolidaySerializer

    def get_queryset(self):
        """Past holidays are history; the editor only shows what is still ahead."""
        rows = super().get_queryset()
        if (self.request.query_params.get("all") or "") != "1":
            rows = rows.filter(date__gte=timezone.localdate())
        return rows


class StaffDeliveryEstimateViewSet(StaffModelViewSet):
    """How long the shop takes, counted in working days."""

    permission_classes = [StaffPermission]
    required_permission = "shipping.rates"
    permission_map = {key: "shipping.rates" for key in
                      ("list", "retrieve", "create", "update", "partial_update", "destroy",
                       "preview")}
    queryset = DeliveryEstimateRule.objects.all().select_related("zone")
    serializer_class = AdminDeliveryEstimateSerializer

    @action(detail=True, methods=["get"])
    def preview(self, request, pk=None):
        """What an order placed right now would be promised under this rule.

        The owner is setting dates for other people, so showing the dates
        themselves beats asking them to count weekends and holidays in their
        head and trust that the code agrees.
        """
        rule = self.get_object()
        return Response(as_iso(estimate_for(rule.zone)) or {})


class StaffShippingCarrierViewSet(StaffModelViewSet):
    """Couriers the shop hands parcels to. Records, not integrations."""

    permission_classes = [StaffPermission]
    required_permission = "shipping.rates"
    permission_map = {key: "shipping.rates" for key in
                      ("list", "retrieve", "create", "update", "partial_update", "destroy",
                       "test_connection")}
    queryset = ShippingCarrier.objects.all()
    serializer_class = AdminShippingCarrierSerializer

    def destroy(self, request, *args, **kwargs):
        carrier = self.get_object()
        if carrier.shipments.exists():
            raise ValidationError(
                {"detail": "Parcels went out with this courier, so it cannot be deleted. "
                           "Switch it off and it stops being offered."}
            )
        return super().destroy(request, *args, **kwargs)

    @action(detail=True, methods=["post"], url_path="test-connection")
    def test_connection(self, request, pk=None):
        """Says plainly that nothing is connected, rather than faking a success.

        No carrier integration is written. A green tick here would be a lie the
        owner only discovers when a real booking fails.
        """
        carrier = self.get_object()
        return Response({
            "connected": False,
            "detail": f"No integration is written for {carrier.name} yet. Parcels are booked "
                      "by hand and their tracking numbers typed in.",
        })


class StaffShipmentViewSet(StaffModelViewSet):
    """Parcels, their contents and everything that happened to them."""

    permission_classes = [StaffPermission]
    required_permission = "shipping.book"
    permission_map = {
        "list": "shipping.book", "retrieve": "shipping.book", "create": "shipping.book",
        "update": "shipping.book", "partial_update": "shipping.book", "destroy": "shipping.book",
        "event": "shipping.book", "outstanding": "shipping.book",
    }
    queryset = (Shipment.objects.all()
                .select_related("order", "carrier", "package")
                .prefetch_related("items__order_item", "events__recorded_by"))
    serializer_class = AdminShipmentSerializer

    def get_queryset(self):
        rows = super().get_queryset()
        order = self.request.query_params.get("order")
        if order and order.isdigit():
            rows = rows.filter(order_id=int(order))
        status_filter = self.request.query_params.get("status")
        if status_filter in dict(Shipment.Status.choices):
            rows = rows.filter(status=status_filter)
        return rows

    def create(self, request, *args, **kwargs):
        """Pack a parcel. Contents are checked against what is left to send."""
        order = get_object_or_404(Order, pk=request.data.get("order"))
        lines = request.data.get("lines")
        if lines is not None and not isinstance(lines, dict):
            raise ValidationError({"lines": "Send a map of order item id to quantity."})
        carrier = None
        if request.data.get("carrier"):
            carrier = get_object_or_404(ShippingCarrier, pk=request.data["carrier"])
        package = None
        if request.data.get("package"):
            package = get_object_or_404(ShippingPackage, pk=request.data["package"])
        try:
            shipment = create_shipment(
                order,
                lines={int(k): int(v) for k, v in lines.items()} if lines else None,
                carrier=carrier, package=package,
                method=str(request.data.get("method", "")),
                tracking_number=str(request.data.get("tracking_number", "")),
                tracking_url=str(request.data.get("tracking_url", "")),
                notes=str(request.data.get("notes", "")),
                user=request.user,
            )
        except FulfilmentError as problem:
            raise ValidationError({"detail": str(problem)})
        return Response(self.get_serializer(shipment).data, status=status.HTTP_201_CREATED)

    def perform_update(self, serializer):
        """Saving a tracking number for the first time tells the customer."""
        before = self.get_object().tracking_number
        shipment = serializer.save()
        if shipment.tracking_number and not before:
            # Written again through the service so the message is raised in one
            # place, whichever screen typed the number in.
            shipment.tracking_number = ""
            set_tracking(shipment, serializer.validated_data.get("tracking_number", ""),
                         user=self.request.user)

    @action(detail=True, methods=["post"])
    def event(self, request, pk=None):
        """Record what the courier said, and let the order follow if it should."""
        shipment = self.get_object()
        wanted = request.data.get("status")
        if wanted not in dict(Shipment.Status.choices):
            raise ValidationError({"status": "That is not a shipment status."})
        try:
            shipment = record_event(
                shipment, wanted,
                note=str(request.data.get("note", ""))[:240],
                location=str(request.data.get("location", ""))[:120],
                user=request.user,
            )
        except FulfilmentError as problem:
            raise ValidationError({"detail": str(problem)})
        return Response(self.get_serializer(shipment).data)

    @action(detail=False, methods=["get"])
    def outstanding(self, request):
        """What is still unpacked on an order, so the editor can offer it."""
        order = get_object_or_404(Order, pk=request.query_params.get("order"))
        left = remaining_to_ship(order)
        return Response({"order": order.id, "number": order.number, "lines": [
            {"order_item": line.id, "sku": line.sku, "name": line.name,
             "ordered": line.quantity, "remaining": left.get(line.id, 0)}
            for line in order.items.all()
        ]})


class StaffPincodeViewSet(StaffModelViewSet):
    """Pincode exceptions: somewhere not served, slower, or priced differently."""

    permission_classes = [StaffPermission]
    required_permission = "shipping.rates"
    permission_map = {key: "shipping.rates" for key in
                      ("list", "retrieve", "create", "update", "partial_update", "destroy", "bulk_import")}
    queryset = PincodeServiceability.objects.all().select_related("zone")
    serializer_class = AdminPincodeSerializer

    def get_queryset(self):
        rows = super().get_queryset()
        search = (self.request.query_params.get("search") or "").strip()
        if search:
            rows = rows.filter(
                Q(pincode__startswith=search) | Q(city__icontains=search) | Q(state__icontains=search)
            )
        available = self.request.query_params.get("delivery_available")
        if available in {"true", "false"}:
            rows = rows.filter(delivery_available=available == "true")
        zone = self.request.query_params.get("zone")
        if zone and zone.isdigit():
            rows = rows.filter(zone_id=int(zone))
        return rows

    @action(detail=False, methods=["post"], url_path="bulk-import")
    @transaction.atomic
    def bulk_import(self, request):
        """Load a CSV of pincodes, updating the ones already here.

        Reported row by row rather than refused wholesale: a thousand-line file
        with three bad rows is worth importing, and the staff member needs to
        know which three. Nothing is written unless the file parses, because a
        half-loaded table is harder to reason about than none.
        """
        upload = request.FILES.get("file")
        if upload is None:
            raise ValidationError({"file": "Choose a CSV file to import."})
        if upload.size > 2 * 1024 * 1024:
            raise ValidationError({"file": "Keep the file under 2 MB."})
        try:
            text = upload.read().decode("utf-8-sig")
        except UnicodeDecodeError:
            raise ValidationError({"file": "Save the file as UTF-8 CSV and try again."})
        reader = csv.DictReader(io.StringIO(text))
        if not reader.fieldnames or "pincode" not in {name.strip().lower() for name in reader.fieldnames}:
            raise ValidationError(
                {"file": "The first row must name the columns, and one of them must be 'pincode'."}
            )
        created = updated = 0
        errors = []
        for number, row in enumerate(reader, start=2):
            clean = {(key or "").strip().lower(): (value or "").strip() for key, value in row.items()}
            code = clean.get("pincode", "")
            if not re.fullmatch(r"[0-9]{6}", code):
                errors.append(f"Row {number}: '{code}' is not a six-digit pincode.")
                continue
            fields = {
                "city": clean.get("city", ""),
                "state": clean.get("state", ""),
                "note": clean.get("note", "")[:180],
            }
            available = clean.get("delivery_available", "")
            if available:
                fields["delivery_available"] = available.lower() in {"1", "true", "yes", "y"}
            days = clean.get("estimated_days", "")
            if days:
                if not days.isdigit():
                    errors.append(f"Row {number}: estimated_days '{days}' is not a whole number.")
                    continue
                fields["estimated_days"] = int(days)
            override = clean.get("shipping_fee_override", "")
            if override:
                try:
                    fields["shipping_fee_override_paise"] = int(round(float(override) * 100))
                except ValueError:
                    errors.append(f"Row {number}: shipping_fee_override '{override}' is not a number.")
                    continue
            _, made = PincodeServiceability.objects.update_or_create(pincode=code, defaults=fields)
            created += 1 if made else 0
            updated += 0 if made else 1
        if errors and not (created or updated):
            raise ValidationError({"file": errors[:20]})
        return Response({"created": created, "updated": updated, "errors": errors[:20],
                         "error_count": len(errors)})


class StaffBannerViewSet(StaffModelViewSet):
    permission_classes = [StaffPermission]
    required_permission = "content.manage"
    permission_map = {"list": "content.manage", "retrieve": "content.manage", "create": "content.manage", "update": "content.manage", "partial_update": "content.manage", "destroy": "content.manage"}
    queryset = HomeBanner.objects.all()
    serializer_class = AdminBannerSerializer


def _reason(error):
    """Flatten a DRF validation error or conflict into one readable sentence."""
    detail = getattr(error, "detail", None)
    if isinstance(detail, dict):
        return " ".join(str(item) for values in detail.values() for item in (values if isinstance(values, list) else [values]))
    if isinstance(detail, list):
        return " ".join(str(item) for item in detail)
    return str(detail or error)


class StaffOrderViewSet(viewsets.ReadOnlyModelViewSet):
    permission_classes = [StaffPermission]
    required_permission = "orders.view"
    permission_map = {"list": "orders.view", "retrieve": "orders.view", "create": "orders.edit", "update": "orders.edit", "partial_update": "orders.edit", "destroy": "orders.edit", "transition": "orders.edit", "bulk_transition": "orders.edit", "archive": "orders.edit", "note": "orders.edit", "bulk_capture": "orders.capture_payment", "record_manual_payment": "orders.capture_payment", "collect_cod": "orders.capture_payment", "review_payment": "orders.capture_payment", "close_unpaid": "orders.capture_payment", "ship_manually": "shipping.book", "invoice": "orders.print", "invoices": "orders.print"}
    queryset = Order.objects.all().select_related("return_request").prefetch_related("items")
    serializer_class = AdminOrderSerializer

    def get_queryset(self):
        queryset = super().get_queryset()
        if self.action != "list":
            return queryset
        params = self.request.query_params
        if term := params.get("search", "").strip():
            queryset = queryset.filter(Q(number__icontains=term) | Q(guest_name__icontains=term) | Q(mobile__icontains=term) | Q(pincode__icontains=term))
        if view := params.get("view", "").strip():
            if view == "unfulfilled":
                queryset = queryset.filter(archived_at__isnull=True, status__in=[Order.Status.PLACED, Order.Status.CONFIRMED, Order.Status.PROCESSING, Order.Status.ON_HOLD, Order.Status.PACKED])
            elif view == "unpaid":
                queryset = queryset.filter(archived_at__isnull=True).exclude(status__in=[Order.Status.CANCELLED, Order.Status.REFUNDED]).exclude(payment_status__in=[Order.PaymentStatus.PAID, Order.PaymentStatus.REFUNDED])
            elif view == "open":
                queryset = queryset.filter(archived_at__isnull=True).exclude(status__in=[Order.Status.CANCELLED, Order.Status.REFUNDED])
            elif view == "archived":
                queryset = queryset.filter(archived_at__isnull=False)
            elif view == "returns":
                queryset = queryset.filter(return_request__isnull=False)
            elif view != "all":
                raise ValidationError({"view": "Invalid order view."})
        if status_filter := params.get("status", "").strip():
            statuses = {"open": [Order.Status.PLACED, Order.Status.CONFIRMED, Order.Status.PROCESSING, Order.Status.PACKED],
                        "returns": [Order.Status.RETURNED, Order.Status.REFUNDED]}
            if status_filter in statuses:
                queryset = queryset.filter(status__in=statuses[status_filter])
            elif status_filter in Order.Status.values:
                queryset = queryset.filter(status=status_filter)
            else:
                raise ValidationError({"status": "Invalid order status filter."})
        if payment := params.get("payment", "").strip():
            if payment not in Order.PaymentStatus.values:
                raise ValidationError({"payment": "Invalid payment status filter."})
            queryset = queryset.filter(payment_status=payment)
            # Money still owed stops being owed once the order is called off.
            # This guarded "COD due" before that status was retired; pending is
            # where an unpaid order sits now, so the exclusion moved with it.
            if payment == Order.PaymentStatus.PENDING:
                queryset = queryset.exclude(status__in=[Order.Status.CANCELLED, Order.Status.REFUNDED])
        if method := params.get("method", "").strip():
            if method not in Order.PaymentMethod.values:
                raise ValidationError({"method": "Invalid payment method filter."})
            queryset = queryset.filter(payment_method=method)
        return queryset

    @action(detail=True, methods=["post"])
    def archive(self, request, pk=None):
        order = self.get_object()
        archived = request.data.get("archived")
        if not isinstance(archived, bool):
            raise ValidationError({"archived": "Choose whether to archive this order."})
        order.archived_at = timezone.now() if archived else None
        order.save(update_fields=["archived_at", "updated_at"])
        return Response(self.get_serializer(order).data)

    @action(detail=True, methods=["post"])
    def note(self, request, pk=None):
        order = self.get_object()
        note = request.data.get("note")
        if not isinstance(note, str) or len(note) > 1000:
            raise ValidationError({"note": "Enter a note of at most 1000 characters."})
        order.staff_note = note.strip()
        order.save(update_fields=["staff_note", "updated_at"])
        return Response(self.get_serializer(order).data)

    @action(detail=True, methods=["post"])
    def transition(self, request, pk=None):
        target = request.data.get("status")
        if target not in Order.Status.values:
            raise ValidationError({"status": "Invalid order status."})
        if target == Order.Status.CANCELLED and "orders.cancel" not in permissions_for_user(request.user):
            raise PermissionDenied("Your account cannot cancel orders.")
        order = change_order_status(pk, target, request.data.get("tracking_number"), request.data.get("staff_note"))
        return Response(self.get_serializer(order).data)

    def _selected(self, request):
        ids = request.data.get("ids")
        if not isinstance(ids, list) or not ids:
            raise ValidationError({"ids": "Select at least one order."})
        if len(ids) > 100:
            raise ValidationError({"ids": "Select at most 100 orders at a time."})
        orders = {order.id: order for order in Order.objects.filter(pk__in=ids)}
        missing = [str(value) for value in ids if value not in orders]
        if missing:
            raise ValidationError({"ids": f"Unknown orders: {', '.join(missing)}."})
        return [orders[value] for value in ids]

    @action(detail=False, methods=["post"], url_path="bulk-transition")
    def bulk_transition(self, request):
        """Move every selected order to `status`, walking the stages in between."""
        target = request.data.get("status")
        if target not in Order.Status.values:
            raise ValidationError({"status": "Invalid order status."})
        if target == Order.Status.CANCELLED and "orders.cancel" not in permissions_for_user(request.user):
            raise PermissionDenied("Your account cannot cancel orders.")
        updated, skipped = [], []
        for order in self._selected(request):
            if order.status == target:
                skipped.append({"number": order.number, "reason": f"Already {order.get_status_display().lower()}."})
                continue
            route = status_route(order.status, target)
            if not route:
                skipped.append({"number": order.number, "reason": f"Cannot move {order.get_status_display().lower()} to {target.replace('_', ' ')}."})
                continue
            try:
                for step in route:
                    # Each hop runs the usual rules: payment, stock and tracking checks.
                    changed = change_order_status(order.id, step, request.data.get("tracking_number"), None)
                updated.append({"number": changed.number, "status": changed.status})
            except (Conflict, ValidationError) as error:
                skipped.append({"number": order.number, "reason": _reason(error)})
        return Response({"updated": updated, "skipped": skipped})

    @action(detail=False, methods=["post"], url_path="bulk-capture")
    def bulk_capture(self, request):
        """Record payment for the selected orders, by whatever means each one allows.

        An online order is re-checked against Razorpay and marked paid only if
        the provider reports a capture. Anything collected outside the store is
        recorded on the order itself, with its reference.
        """
        captured, skipped = [], []
        for order in self._selected(request):
            if order.payment_status == Order.PaymentStatus.PAID:
                skipped.append({"number": order.number, "reason": "Already paid."})
                continue
            if order.payment_method == Order.PaymentMethod.MANUAL or not order.razorpay_order_id:
                skipped.append({"number": order.number, "reason": "Record a manual payment on the order, with its reference."})
                continue
            try:
                payments = fetch_razorpay_order_payments(order.razorpay_order_id)
                paid = next((item for item in payments if item.get("status") == "captured"), None)
                if not paid:
                    skipped.append({"number": order.number, "reason": "Razorpay reports no captured payment."})
                    continue
                order = mark_order_paid(order.razorpay_order_id, paid)
                captured.append({"number": order.number, "amount_paise": order.total_paise})
            except Exception as error:  # provider or network failure must not fail the batch
                skipped.append({"number": order.number, "reason": str(error) or "Could not reach Razorpay."})
        return Response({"captured": captured, "skipped": skipped})

    @action(detail=False, methods=["get"], url_path="invoices")
    def invoices(self, request):
        """One printable page holding every selected order summary."""
        raw = request.query_params.get("ids", "")
        ids = [value for value in raw.split(",") if value.isdigit()][:100]
        if not ids:
            raise ValidationError({"ids": "Select at least one order."})
        orders = Order.objects.filter(pk__in=ids).prefetch_related("items")
        if not orders:
            raise ValidationError({"ids": "No matching orders."})
        # Paperwork carries the configured store name, not a name baked into the code.
        store_name = escape(StoreSettings.current().store_name or "")
        blocks = []
        for order in orders:
            items = "".join(
                f"<tr><td>{escape(item.name)}{(' · ' + escape(item.option_label)) if item.option_label else ''}</td><td>{item.quantity}</td><td>₹{item.line_total_paise / 100:,.2f}</td></tr>"
                for item in order.items.all()
            )
            blocks.append(
                f"<section><h1>{store_name} · Order summary</h1><p><strong>{escape(order.number)}</strong> · {order.created_at.strftime('%d %b %Y')}</p>"
                f"<p>{escape(order.guest_name)}<br>{escape(order.street_address)}<br>{escape(order.city)}, {escape(order.state)} {escape(order.pincode)}<br>{escape(order.mobile)}</p>"
                f"<table><thead><tr><th>Item</th><th>Qty</th><th>Amount</th></tr></thead><tbody>{items}</tbody></table>"
                f"<div class='totals'>Subtotal ₹{order.subtotal_paise/100:,.2f}<br>Discount −₹{order.discount_paise/100:,.2f}<br>"
                f"Shipping ₹{order.shipping_paise/100:,.2f}<br><strong>Total ₹{order.total_paise/100:,.2f}</strong><br>"
                f"Payment: {escape(order.get_payment_status_display())}</div>"
                f"<p class='note'>This printable order summary is not a GST tax invoice. Configure and verify tax invoice details before issuing one.</p></section>"
            )
        html = (f"<!doctype html><html><head><meta charset='utf-8'><title>{store_name} order summaries</title><style>"
                "body{font:14px Arial;color:#243329;margin:0}section{max-width:760px;margin:0 auto;padding:40px 20px;page-break-after:always}"
                "section:last-child{page-break-after:auto}h1{font-size:26px}table{width:100%;border-collapse:collapse;margin:24px 0}"
                "td,th{padding:10px;border-bottom:1px solid #ddd;text-align:left}.totals{text-align:right;line-height:2}"
                ".note{color:#8a6243;background:#fff4e7;padding:12px}</style></head><body>"
                + "".join(blocks) + "<script>window.print()</script></body></html>")
        return HttpResponse(html, content_type="text/html")

    @action(detail=True, methods=["post"])
    def review_payment(self, request, pk=None):
        order = self.get_object()
        if not order.razorpay_order_id:
            raise ValidationError({"payment": "This order has no Razorpay payment attempt."})
        provider_order = fetch_razorpay_order(order.razorpay_order_id)
        payments = fetch_razorpay_order_payments(order.razorpay_order_id)
        if (provider_order.get("id") != order.razorpay_order_id or provider_order.get("amount") != order.total_paise
                or provider_order.get("currency") != "INR"):
            raise ValidationError({"payment": "Razorpay order details do not match."})
        captured = next((item for item in payments if item.get("status") == "captured"), None)
        if captured and order.status != Order.Status.CANCELLED:
            order = mark_order_paid(order.razorpay_order_id, captured)
        return Response({"order": self.get_serializer(order).data, "provider_status": provider_order.get("status"),
                         "attempts": provider_order.get("attempts", 0),
                         "payments": [{"id": item.get("id"), "status": item.get("status"), "amount": item.get("amount")} for item in payments],
                         "can_close": order.payment_status == Order.PaymentStatus.PENDING and order.status == Order.Status.PLACED
                         and order.payment_expires_at and order.payment_expires_at <= timezone.now() - timedelta(days=7)
                         and provider_order.get("status") == "created" and provider_order.get("attempts") == 0
                         and provider_order.get("amount_paid") == 0 and not payments})

    @action(detail=True, methods=["post"])
    def close_unpaid(self, request, pk=None):
        order = self.get_object()
        if not order.razorpay_order_id:
            raise ValidationError({"payment": "This is not an online order."})
        provider_order = fetch_razorpay_order(order.razorpay_order_id)
        payments = fetch_razorpay_order_payments(order.razorpay_order_id)
        if (provider_order.get("id") != order.razorpay_order_id or provider_order.get("status") != "created"
                or provider_order.get("amount") != order.total_paise or provider_order.get("currency") != "INR"
                or provider_order.get("amount_paid") != 0 or provider_order.get("attempts") != 0 or payments):
            raise ValidationError({"payment": "Provider shows a payment attempt or mismatch. Keep stock reserved and review manually."})
        order = release_unpaid_order(order.id)
        return Response(self.get_serializer(order).data)

    @action(detail=True, methods=["post"], url_path="record-manual-payment")
    def record_manual_payment(self, request, pk=None):
        """Record money that arrived outside the store, against a reference.

        Switching an order to manual is deliberate and auditable: it needs a
        reference, refuses an order that is already paid, and refuses one whose
        Razorpay attempt might still capture, so the same money is never counted twice.
        """
        order = self.get_object()
        reference = str(request.data.get("reference", "")).strip()
        if not reference:
            raise ValidationError({"reference": "Enter the bank, UPI or receipt reference for this payment."})
        if order.payment_status == Order.PaymentStatus.PAID:
            raise ValidationError({"payment_status": "This order is already paid."})
        if order.status in {Order.Status.CANCELLED, Order.Status.REFUNDED}:
            raise ValidationError({"status": "This order is closed."})
        if order.razorpay_order_id and order.payment_status == Order.PaymentStatus.PENDING:
            raise ValidationError({"payment": "Review the Razorpay attempt before recording a manual payment, so one payment is not counted twice."})
        order.payment_method = Order.PaymentMethod.MANUAL
        order.payment_status = Order.PaymentStatus.PAID
        order.manual_payment_reference = reference
        order.paid_at = timezone.now()
        order.save(update_fields=["payment_method", "payment_status", "manual_payment_reference", "paid_at", "updated_at"])
        queue_notification(order, "payment_received")
        return Response(self.get_serializer(order).data)

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def ship_manually(self, request, pk=None):
        """Record a shipment handed to a courier by hand.

        The same gates as a booked shipment apply, so a manual dispatch cannot skip
        payment or jump ahead of packing. Saving the courier and tracking number is
        what marks the order shipped; the transition then queues the customer's
        notification exactly as a provider booking would.
        """
        order = Order.objects.select_for_update().get(pk=pk)
        courier = str(request.data.get("courier", "")).strip()
        tracking_number = str(request.data.get("tracking_number", "")).strip()
        tracking_url = str(request.data.get("tracking_url", "")).strip()
        if not courier:
            raise ValidationError({"courier": "Name the courier this parcel went out with."})
        if not tracking_number:
            raise ValidationError({"tracking_number": "Enter the tracking number the courier gave you."})
        if tracking_url and not tracking_url.startswith(("http://", "https://")):
            raise ValidationError({"tracking_url": "A tracking link must start with http:// or https://."})
        if order.status not in {Order.Status.CONFIRMED, Order.Status.PROCESSING, Order.Status.PACKED, Order.Status.SHIPPED}:
            raise ValidationError({"status": "Confirm and prepare the order before shipping it."})
        # Every method now pays before it ships. Cash on delivery was the one
        # exception and it no longer exists.
        if order.payment_status != Order.PaymentStatus.PAID:
            raise ValidationError({"payment": "Record the payment before shipping."})
        order.courier = courier
        order.tracking_number = tracking_number
        order.tracking_url = tracking_url
        order.save(update_fields=["courier", "tracking_number", "tracking_url", "updated_at"])
        # The flat fields above are what this screen has always written, and the
        # account page and invoices still read them. A Shipment is recorded
        # beside them so one dispatch leaves one parcel with one history,
        # whichever screen the dispatch was done from.
        if not order.shipments.exists():
            try:
                shipment = create_shipment(
                    order, carrier=ShippingCarrier.objects.filter(name__iexact=courier).first(),
                    method=order.shipping_method, tracking_number=tracking_number,
                    tracking_url=tracking_url, user=request.user,
                )
                record_event(shipment, Shipment.Status.SHIPPED,
                             note=f"Dispatched by hand with {courier}", user=request.user,
                             move_order=False)
            except FulfilmentError:
                # Nothing left to pack, which means a parcel already covers it.
                pass
        if order.status != Order.Status.SHIPPED:
            order = change_order_status(order.pk, Order.Status.SHIPPED, tracking_number=tracking_number)
        return Response(self.get_serializer(order).data)

    @action(detail=True, methods=["get"])
    def invoice(self, request, pk=None):
        order = self.get_object()
        store_name = escape(StoreSettings.current().store_name or "")
        items = "".join(f"<tr><td>{escape(item.name)}{(' · ' + escape(item.option_label)) if item.option_label else ''}</td><td>{item.quantity}</td><td>₹{item.line_total_paise / 100:,.2f}</td></tr>" for item in order.items.all())
        html = f"""<!doctype html><html><head><meta charset='utf-8'><title>{escape(order.number)} order summary</title><style>body{{font:14px Arial;max-width:760px;margin:50px auto;padding:20px;color:#243329}}h1{{font-size:30px}}table{{width:100%;border-collapse:collapse;margin:28px 0}}td,th{{padding:12px;border-bottom:1px solid #ddd;text-align:left}}.totals{{text-align:right;line-height:2}}.note{{color:#8a6243;background:#fff4e7;padding:12px}}</style></head><body><h1>{store_name} · Order summary</h1><p><strong>{escape(order.number)}</strong> · {order.created_at.strftime('%d %b %Y')}</p><p>{escape(order.guest_name)}<br>{escape(order.street_address)}<br>{escape(order.city)}, {escape(order.state)} {escape(order.pincode)}<br>{escape(order.mobile)}</p><table><thead><tr><th>Item</th><th>Qty</th><th>Amount</th></tr></thead><tbody>{items}</tbody></table><div class='totals'>Subtotal ₹{order.subtotal_paise/100:,.2f}<br>Discount −₹{order.discount_paise/100:,.2f}<br>Shipping ₹{order.shipping_paise/100:,.2f}<br><strong>Total ₹{order.total_paise/100:,.2f}</strong><br>Payment: {escape(order.get_payment_status_display())}</div><p class='note'>This printable order summary is not a GST tax invoice. Configure and verify tax invoice details before issuing one.</p><script>window.print()</script></body></html>"""
        return HttpResponse(html, content_type="text/html")


class StaffReturnViewSet(viewsets.ReadOnlyModelViewSet):
    permission_classes = [StaffPermission]
    required_permission = "orders.refund"
    permission_map = {"list": "orders.refund", "retrieve": "orders.refund", "create": "orders.refund", "update": "orders.refund", "partial_update": "orders.refund", "destroy": "orders.refund"}
    queryset = ReturnRequest.objects.select_related("order").all().order_by("-created_at")
    serializer_class = AdminReturnSerializer

    def get_queryset(self):
        queryset = super().get_queryset().prefetch_related("order__items")
        if self.action != "list":
            return queryset
        if status_filter := self.request.query_params.get("status", "").strip():
            if status_filter not in ReturnRequest.Status.values:
                raise ValidationError({"status": "Invalid return status filter."})
            queryset = queryset.filter(status=status_filter)
        if term := self.request.query_params.get("search", "").strip():
            queryset = queryset.filter(Q(order__number__icontains=term) | Q(order__guest_name__icontains=term) | Q(order__mobile__icontains=term) | Q(reason__icontains=term))
        return queryset

    @action(detail=True, methods=["post"])
    def transition(self, request, pk=None):
        item = self.get_object()
        target = request.data.get("status")
        allowed = {"requested": {"approved", "rejected"}, "approved": {"received", "rejected"}}
        if target not in allowed.get(item.status, set()):
            raise ValidationError({"status": "Invalid return transition."})
        item.status = target
        item.staff_note = str(request.data.get("staff_note", ""))[:1000]
        item.save(update_fields=["status", "staff_note", "updated_at"])
        if target == "received":
            # The goods are back on the shelf, so they go back on hand. Guarded by
            # the transition map above, which only reaches "received" once.
            restock_return(item, actor=request.user if request.user.is_authenticated else None)
        if target == "received" and item.order.status == Order.Status.DELIVERED:
            item.order.status = Order.Status.RETURNED
            item.order.save(update_fields=["status", "updated_at"])
        return Response(self.get_serializer(item).data)

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def refund(self, request, pk=None):
        item = ReturnRequest.objects.select_related("order").select_for_update().get(pk=pk)
        if item.status != ReturnRequest.Status.RECEIVED or item.refund_status:
            raise ValidationError({"status": "Receive the return before recording a refund."})
        order = item.order
        if order.payment_method == Order.PaymentMethod.MANUAL:
            reference = str(request.data.get("manual_reference", "")).strip()
            if not reference:
                raise ValidationError({"manual_reference": "Record the reference for this manual refund."})
            item.refund_status = "processed"
            item.staff_note = f"Manual refund: {reference}"
            item.status = ReturnRequest.Status.REFUNDED
            order.payment_status = Order.PaymentStatus.REFUNDED
            order.status = Order.Status.REFUNDED
            order.save(update_fields=["payment_status", "status", "updated_at"])
            queue_notification(order, "refund_processed")
        else:
            if not order.razorpay_payment_id:
                raise ValidationError({"payment": "No captured Razorpay payment is recorded."})
            result = refund_razorpay_payment(order.razorpay_payment_id, order.total_paise, f"return-{item.id}")
            item.razorpay_refund_id = result["id"]
            item.refund_status = result.get("status") or "pending"
            if item.refund_status == "processed":
                item.status = ReturnRequest.Status.REFUNDED
                order.payment_status = Order.PaymentStatus.REFUNDED
                order.status = Order.Status.REFUNDED
                order.save(update_fields=["payment_status", "status", "updated_at"])
                queue_notification(order, "refund_processed")
        item.save()
        return Response(self.get_serializer(item).data)


# The store settings row also holds the delivery rates, so the two are granted
# separately: editing rates does not imply editing checkout rules or policies.
@api_view(["GET"])
@permission_classes([IsAdminUser])
@require_permission("staff.manage")
def staff_permission_catalogue(request):
    """Everything that can be granted, and the roles that fill it in."""
    return Response({
        "groups": [
            {"key": key, "label": label,
             "permissions": [{"code": code, "label": name, "help": help_text} for code, name, help_text in items]}
            for key, label, items in CATALOGUE
        ],
        "roles": [{"key": key, "label": label, "description": description, "permissions": perms}
                  for key, (label, description, perms) in ROLES.items()],
    })


@api_view(["GET"])
@permission_classes([IsAdminUser])
@require_permission("staff.manage")
def staff_members(request):
    """Staff accounts and what each may do."""
    people = get_user_model().objects.filter(is_staff=True).select_related("staff_profile").order_by("username")
    return Response([_staff_row(person) for person in people])


@api_view(["PATCH", "DELETE"])
@permission_classes([IsAdminUser])
@require_permission("staff.manage")
def staff_member_detail(request, user_id):
    person = get_object_or_404(get_user_model(), pk=user_id, is_staff=True)
    if person.is_superuser:
        raise ValidationError({"permissions": "The store owner always keeps every permission."})
    if person == request.user:
        raise ValidationError({"permissions": "You cannot change your own permissions."})

    if request.method == "DELETE":
        # The account goes; the work it did does not. StockMovement.actor is
        # SET_NULL, so every adjustment this person made keeps its figures and
        # its date and simply stops naming them.
        username = person.username
        person.delete()
        return Response({"removed": username}, status=status.HTTP_204_NO_CONTENT)

    role = str(request.data.get("role", "")).strip() or "custom"
    if role not in ROLES:
        raise ValidationError({"role": "Unknown role."})
    granted = request.data.get("permissions")
    if granted is None:
        granted = ROLES[role][2]
    if not isinstance(granted, list):
        raise ValidationError({"permissions": "Send a list of permission codes."})
    unknown = [code for code in granted if code not in ALL_PERMISSIONS]
    if unknown:
        raise ValidationError({"permissions": f"Unknown permissions: {', '.join(unknown)}."})

    profile, _ = StaffProfile.objects.get_or_create(user=person)
    profile.role = role
    # Store the effective set: ticking a box for one person never changes another
    # who happens to share their role.
    profile.permissions = [code for code in ALL_PERMISSIONS if code in set(granted)]
    profile.save()
    return Response(_staff_row(person))


def _staff_row(person):
    profile = getattr(person, "staff_profile", None)
    return {
        "id": person.id,
        "username": person.get_username(),
        "email": person.email,
        "is_owner": person.is_superuser,
        "role": "owner" if person.is_superuser else (profile.role if profile else "custom"),
        "permissions": sorted(permissions_for_user(person)),
        "last_login": person.last_login,
    }


# Delivery pricing lives in Shipping and delivery now; only the home state
# remains here, as a plain fact about the shop.
SHIPPING_SETTING_FIELDS = {"home_state"}


@api_view(["GET", "PATCH"])
@permission_classes([IsAdminUser])
def staff_settings(request):
    allowed = permissions_for_user(request.user)
    if not ({"settings.manage", "shipping.rates"} & allowed):
        raise PermissionDenied("Your account does not have permission for this.")
    settings = StoreSettings.current()
    if request.method == "PATCH":
        changed = set(request.data.keys())
        needed = "shipping.rates" if changed and changed <= SHIPPING_SETTING_FIELDS else "settings.manage"
        if needed not in allowed:
            raise PermissionDenied("Your account does not have permission to change these settings.")
        serializer = AdminSettingsSerializer(settings, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
    return Response(AdminSettingsSerializer(settings).data)


@api_view(["GET"])
@permission_classes([IsAdminUser])
@require_permission("reports.view")
def staff_dashboard(request):
    try:
        days = int(request.query_params.get("days", "30"))
    except ValueError:
        raise ValidationError({"days": "Choose 7, 30 or 90 days."})
    if days not in {7, 30, 90}:
        raise ValidationError({"days": "Choose 7, 30 or 90 days."})
    today = timezone.localdate()
    start_date = today - timedelta(days=days - 1)
    start = timezone.make_aware(datetime.combine(start_date, time.min))
    previous_start = start - timedelta(days=days)
    paid = Order.objects.filter(payment_status=Order.PaymentStatus.PAID).exclude(status__in=[Order.Status.CANCELLED, Order.Status.REFUNDED])
    period_paid = paid.filter(paid_at__gte=start)
    orders_in_period = Order.objects.filter(created_at__gte=start)
    total_sales = period_paid.aggregate(total=Sum("total_paise"))["total"] or 0
    previous_sales = paid.filter(paid_at__gte=previous_start, paid_at__lt=start).aggregate(total=Sum("total_paise"))["total"] or 0
    buckets = {row["day"].isoformat(): row for row in period_paid.annotate(day=TruncDate("paid_at")).values("day").annotate(total_paise=Sum("total_paise"), orders=Count("id"))}
    revenue = [{"day": (start_date + timedelta(days=index)).isoformat(),
                "total_paise": buckets.get((start_date + timedelta(days=index)).isoformat(), {}).get("total_paise", 0),
                "orders": buckets.get((start_date + timedelta(days=index)).isoformat(), {}).get("orders", 0)} for index in range(days)]
    # Daily series behind the Orders, Customers and Products cards. Orders and
    # customers are counted when the order was placed, matching their headline
    # figures; customers are distinct mobile numbers, so one guest ordering twice
    # in a day counts once.
    placed_buckets = {
        row["day"].isoformat(): row
        for row in orders_in_period.annotate(day=TruncDate("created_at")).values("day").annotate(
            orders=Count("id"), customers=Count("mobile", distinct=True)
        )
    }
    product_buckets = {
        row["day"].isoformat(): row["products"]
        for row in Product.objects.filter(created_at__gte=start).annotate(day=TruncDate("created_at")).values("day").annotate(products=Count("id"))
    }
    activity = []
    for index in range(days):
        key = (start_date + timedelta(days=index)).isoformat()
        bucket = placed_buckets.get(key, {})
        activity.append({
            "day": key,
            "orders": bucket.get("orders", 0),
            "customers": bucket.get("customers", 0),
            "products": product_buckets.get(key, 0),
        })
    top = list(OrderItem.objects.filter(order__in=period_paid).values("sku", "name").annotate(quantity=Sum("quantity"), sales_paise=Sum("line_total_paise")).order_by("-quantity", "sku")[:5])
    summary = {row["status"]: row["count"] for row in orders_in_period.values("status").annotate(count=Count("id"))}
    return Response({
        "period": {"days": days, "start": start_date.isoformat(), "end": today.isoformat()},
        "total_sales_paise": total_sales,
        "previous_sales_paise": previous_sales,
        "total_orders": orders_in_period.count(),
        "total_customers": orders_in_period.values("mobile").distinct().count(),
        "total_products": Product.objects.count(),
        "orders_to_fulfil": Order.objects.filter(archived_at__isnull=True, status__in=[Order.Status.PLACED, Order.Status.CONFIRMED, Order.Status.PROCESSING, Order.Status.ON_HOLD, Order.Status.PACKED]).count(),
        "unpaid_orders": Order.objects.filter(archived_at__isnull=True).exclude(status__in=[Order.Status.CANCELLED, Order.Status.REFUNDED]).exclude(payment_status__in=[Order.PaymentStatus.PAID, Order.PaymentStatus.REFUNDED]).count(),
        "return_requests": ReturnRequest.objects.filter(status__in=[ReturnRequest.Status.REQUESTED, ReturnRequest.Status.APPROVED, ReturnRequest.Status.RECEIVED]).count(),
        "draft_products": Product.objects.filter(status=Product.Status.DRAFT).count(),
        "products_active": Product.objects.filter(status=Product.Status.ACTIVE).count(),
        "low_stock_variants": Variant.objects.filter(is_active=True, stock_on_hand__gt=0, stock_on_hand__lte=5).count(),
        "unpaid_paise": Order.objects.filter(payment_status=Order.PaymentStatus.PENDING).exclude(status=Order.Status.CANCELLED).aggregate(total=Sum("total_paise"))["total"] or 0,
        "out_of_stock_variants": Variant.objects.filter(is_active=True, stock_on_hand=0).count(),
        "revenue_chart": revenue,
        "activity_chart": activity,
        "top_selling_products": top,
        "order_status_summary": summary,
    })


@api_view(["GET"])
@permission_classes([IsAdminUser])
@require_permission("orders.capture_payment")
def staff_payment_summary(request):
    orders = Order.objects.all()
    breakdown = {}
    for value, title in Order.PaymentStatus.choices:
        queryset = orders.filter(payment_status=value)
        if value == Order.PaymentStatus.PENDING:
            queryset = queryset.exclude(status__in=[Order.Status.CANCELLED, Order.Status.REFUNDED])
        breakdown[value] = {
            "label": title,
            "count": queryset.count(),
            "total_paise": queryset.aggregate(total=Sum("total_paise"))["total"] or 0,
        }
    key_id = os.getenv("RAZORPAY_KEY_ID", "").strip()
    key_secret = os.getenv("RAZORPAY_KEY_SECRET", "").strip()
    webhook_secret = os.getenv("RAZORPAY_WEBHOOK_SECRET", "").strip()
    if key_id.startswith("rzp_live_"):
        mode = "live"
    elif key_id.startswith("rzp_test_"):
        mode = "test"
    else:
        mode = "not_configured"
    masked_key = f"{key_id[:9]}••••{key_id[-4:]}" if len(key_id) > 13 else ""
    return Response({
        "breakdown": breakdown,
        "total_orders": orders.count(),
        "razorpay": {
            "configured": bool(key_id and key_secret),
            "mode": mode,
            "masked_key_id": masked_key,
            "webhook_configured": bool(webhook_secret),
        },
    })


@api_view(["GET"])
@permission_classes([IsAdminUser])
@require_permission("orders.refund")
def staff_return_summary(request):
    rows = ReturnRequest.objects.select_related("order")
    breakdown = {value: {"label": title, "count": rows.filter(status=value).count(),
                         "total_paise": rows.filter(status=value).aggregate(total=Sum("order__total_paise"))["total"] or 0}
                 for value, title in ReturnRequest.Status.choices}
    return Response({"breakdown": breakdown,
                     "pending_refunds": rows.filter(status=ReturnRequest.Status.RECEIVED).count(),
                     "provider_pending": rows.exclude(refund_status="").exclude(refund_status="processed").count()})


@api_view(["GET"])
@permission_classes([IsAdminUser])
@require_permission("customers.view")
def staff_customers(request):
    """One row per guest, keyed on the mobile number used at checkout.

    The store has no accounts, so a "customer" is a mobile number and whatever
    the most recent order said about them. `search`, `view` and `sort` mirror the
    controls on the Customers screen so the list is narrowed in SQL rather than
    in the browser.
    """
    orders = Order.objects.all()
    if term := request.query_params.get("search", "").strip():
        orders = orders.filter(Q(mobile__icontains=term) | Q(guest_name__icontains=term) | Q(number__icontains=term))
    customers = orders.values("mobile").annotate(
        total_orders=Count("id"), first_order_at=Min("created_at"), last_order_at=Max("created_at"),
        collected_paise=Sum("total_paise", filter=Q(payment_status=Order.PaymentStatus.PAID)),
        refunded_paise=Sum("total_paise", filter=Q(payment_status=Order.PaymentStatus.REFUNDED)),
    )
    view = request.query_params.get("view", "all")
    if view == "repeat":
        customers = customers.filter(total_orders__gt=1)
    elif view == "new":
        # First ordered within the last 30 days.
        customers = customers.filter(first_order_at__gte=timezone.now() - timedelta(days=30))
    elif view != "all":
        raise ValidationError({"view": "Choose all, repeat or new."})
    orderings = {
        "recent": ("-last_order_at", "mobile"),
        "oldest": ("last_order_at", "mobile"),
        "spend": ("-collected_paise", "mobile"),
        "orders": ("-total_orders", "mobile"),
    }
    sort = request.query_params.get("sort", "recent")
    if sort not in orderings:
        raise ValidationError({"sort": "Unknown sort."})
    customers = customers.order_by(*orderings[sort])[:120]

    # The name and the place come from each guest's most recent order. Fetched in
    # one query keyed by mobile rather than one query per row, which is what the
    # previous loop did.
    numbers = [row["mobile"] for row in customers]
    latest = {}
    for order in Order.objects.filter(mobile__in=numbers).order_by("mobile", "-created_at"):
        latest.setdefault(order.mobile, order)
    result = []
    for row in customers:
        order = latest.get(row["mobile"])
        result.append({
            **row,
            "name": order.guest_name if order else "",
            "city": order.city if order else "",
            "state": order.state if order else "",
            "masked_mobile": f"******{row['mobile'][-4:]}",
            "collected_paise": row["collected_paise"] or 0,
            "refunded_paise": row["refunded_paise"] or 0,
        })
    return Response(result)


@api_view(["GET"])
@permission_classes([IsAdminUser])
@require_permission("customers.view")
def staff_customer_detail(request, mobile):
    orders = Order.objects.filter(mobile=mobile).prefetch_related("items")
    if not orders.exists():
        return Response({"detail": "Customer was not found."}, status=status.HTTP_404_NOT_FOUND)
    latest = orders.first()
    addresses, seen = [], set()
    for order in orders:
        key = (order.street_address, order.city, order.state, order.pincode)
        if key not in seen:
            seen.add(key)
            addresses.append({"street_address": order.street_address, "city": order.city, "state": order.state, "pincode": order.pincode})
    collected = orders.filter(payment_status=Order.PaymentStatus.PAID).aggregate(total=Sum("total_paise"))["total"] or 0
    refunded = orders.filter(payment_status=Order.PaymentStatus.REFUNDED).aggregate(total=Sum("total_paise"))["total"] or 0
    return Response({"name": latest.guest_name, "mobile": mobile, "total_orders": orders.count(),
                     "collected_paise": collected, "refunded_paise": refunded,
                     "first_order_at": orders.last().created_at, "last_order_at": latest.created_at,
                     "addresses": addresses,
                     "orders": [{"id": order.id, "number": order.number, "created_at": order.created_at,
                                 "status": order.status, "payment_method": order.payment_method,
                                 "payment_status": order.payment_status, "total_paise": order.total_paise,
                                 "city": order.city, "pincode": order.pincode,
                                 "items": [{"name": item.name, "option": item.option_label, "quantity": item.quantity} for item in order.items.all()]}
                                for order in orders]})


@api_view(["GET"])
@permission_classes([IsAdminUser])
@require_permission("inventory.adjust")
def staff_stock_history(request):
    queryset = StockMovement.objects.select_related("variant", "actor", "order")
    if variant_id := request.query_params.get("variant"):
        queryset = queryset.filter(variant_id=variant_id)
    return Response([{"id": m.id, "created_at": m.created_at, "sku": m.variant.sku,
                      "delta": m.delta, "reason": m.reason, "note": m.note,
                      "order": m.order.number if m.order else None,
                      "actor": m.actor.get_username() if m.actor else None}
                   for m in queryset[:200]])


@api_view(["GET"])
@permission_classes([IsAdminUser])
@require_permission("products.view")
def staff_inventory_summary(request):
    """The inventory totals, in Shopify's four states.

    Every figure is computed from the same annotated queryset the table uses, so
    a tile and the rows it filters to can never disagree.
    """
    active = Variant.objects.filter(is_active=True).annotate(
        committed_units=Coalesce(Variant.committed_subquery(), Value(0)),
    ).annotate(
        available_units=Greatest(F("stock_on_hand") - F("committed_units") - F("unavailable"), Value(0)),
    )
    totals = active.aggregate(
        on_hand=Sum("stock_on_hand"), unavailable=Sum("unavailable"),
        incoming=Sum("incoming"), committed=Sum("committed_units"), available=Sum("available_units"),
    )
    return Response({
        "active_skus": active.count(),
        "units_on_hand": totals["on_hand"] or 0,
        "committed": totals["committed"] or 0,
        "unavailable": totals["unavailable"] or 0,
        "incoming": totals["incoming"] or 0,
        "available": totals["available"] or 0,
        "low_stock": active.filter(available_units__gt=0, available_units__lte=LOW_STOCK_AT).count(),
        "out_of_stock": active.filter(available_units=0).count(),
    })
