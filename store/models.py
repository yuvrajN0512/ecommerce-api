"""Catalogue, inventory, and guest-order records for the single 3D Evolution store."""

import uuid

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator, RegexValidator
from django.db import models
from django.db.models import F, Q

pin_validator = RegexValidator(r"^[0-9]{6}$", "Enter exactly six digits.")
phone_validator = RegexValidator(r"^[0-9]{10}$", "Enter a 10-digit mobile number.")


class Category(models.Model):
    name = models.CharField(max_length=100)
    slug = models.SlugField(unique=True)
    parent = models.ForeignKey("self", null=True, blank=True, related_name="children", on_delete=models.PROTECT)
    description = models.TextField(blank=True)
    headline = models.CharField(max_length=180, blank=True)
    image_url = models.URLField(blank=True)
    eyebrow = models.CharField(max_length=80, blank=True)
    seo_title = models.CharField(max_length=180, blank=True)
    seo_description = models.CharField(max_length=320, blank=True)
    # Delivery is priced per product type: a category with its own rates overrides the
    # store-wide ones for orders containing it. Null means "use the store rate"; an
    # explicit 0 is deliberate free delivery for this category.
    home_state_shipping_fee_paise = models.PositiveIntegerField(null=True, blank=True, default=None)
    standard_shipping_fee_paise = models.PositiveIntegerField(null=True, blank=True, default=None)
    show_in_navigation = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    sort_order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["sort_order", "name"]
        verbose_name_plural = "Categories"

    def __str__(self):
        return f"{self.parent} / {self.name}" if self.parent else self.name


class Product(models.Model):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        ACTIVE = "active", "Active"
        ARCHIVED = "archived", "Archived"

    # Long enough for real shop handles; 50 truncated distinct products onto each other.
    slug = models.SlugField(unique=True, max_length=140)
    name = models.CharField(max_length=180)
    # Top-level range, e.g. "3D Printer", "Filament". `brand` carries the maker.
    category = models.CharField(max_length=80)
    category_ref = models.ForeignKey(Category, null=True, blank=True, related_name="products", on_delete=models.PROTECT)
    description = models.TextField(blank=True)
    brand = models.CharField(max_length=80, blank=True)
    tags = models.JSONField(default=list, blank=True)
    seo_title = models.CharField(max_length=180, blank=True)
    seo_description = models.CharField(max_length=320, blank=True)
    color = models.CharField(max_length=80, blank=True)
    color_hex = models.CharField(max_length=7, blank=True, default="")
    image = models.ImageField(upload_to="products/", blank=True)
    image_url = models.URLField(blank=True)
    gallery_urls = models.JSONField(default=list, blank=True)
    # A single product video, shown after the photographs.
    video_url = models.URLField(blank=True)
    # What this product's two variant axes are called, e.g. "Material" and "Size".
    # Only the labels differ per product; the values still live on the variant.
    option_one_name = models.CharField(max_length=40, blank=True, default="Size")
    option_two_name = models.CharField(max_length=40, blank=True, default="Colour")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.DRAFT)
    # Drives the homepage's "Hot selling" row.
    featured = models.BooleanField(default=False)
    # Drives the homepage's "Browse our latest products" row. That shelf used to
    # be whatever eight in-stock products happened to come first, with nothing
    # the owner could set. With none of these ticked it still falls back to that,
    # so the row is never empty on a store that has not chosen any.
    show_in_latest = models.BooleanField(default=False)
    is_preorder = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "id"]
        indexes = [models.Index(fields=["category", "status"]), models.Index(fields=["brand", "status"])]

    def __str__(self):
        return self.name


class Variant(models.Model):
    product = models.ForeignKey(Product, related_name="variants", on_delete=models.PROTECT)
    sku = models.CharField(max_length=80, unique=True)
    # Free-form option slots: "Combo (with AMS)" and "Black", or a size and colour.
    option_one = models.CharField(max_length=60, blank=True)
    option_two = models.CharField(max_length=60, blank=True)
    price_paise = models.PositiveIntegerField(validators=[MinValueValidator(1)])
    compare_at_paise = models.PositiveIntegerField(null=True, blank=True)
    # What the item costs us. Staff-only: it must never reach a public serializer.
    cost_paise = models.PositiveIntegerField(null=True, blank=True)
    barcode = models.CharField(max_length=60, blank=True)
    # The swatch colour for this variant, when the option axis is a colour.
    # Per variant rather than per product: one product now carries every colour.
    color_hex = models.CharField(max_length=7, blank=True, default="")
    # The photograph of this colourway. Blank falls back to the product's own
    # image, so a product whose variants are not visually distinct needs none.
    image_url = models.URLField(blank=True)
    # Every shot of this colourway. One product now carries a whole family, so
    # a single merged gallery would show all of them at once: the thumbnails
    # belong to the colour on show, not to the product.
    gallery_urls = models.JSONField(default=list, blank=True)
    weight_grams = models.PositiveIntegerField(default=0)
    length_cm = models.PositiveIntegerField(default=0)
    width_cm = models.PositiveIntegerField(default=0)
    height_cm = models.PositiveIntegerField(default=0)
    # The four inventory states, as Shopify counts them:
    #
    #   on hand   = everything physically in the warehouse
    #   committed = sold on an order that has not shipped yet (derived from
    #               OrderItem, never stored, so it cannot drift from the orders)
    #   unavailable = on hand but not sellable: damaged, held for quality control
    #   available = on hand - committed - unavailable, which is what a shopper
    #               can buy and what the storefront tests for stock
    #
    # `stock_on_hand` keeps its name because it is read in migrations, fixtures
    # and the Django admin, but it now means on hand and is no longer reduced
    # when an order is placed -- only when that order ships.
    stock_on_hand = models.PositiveIntegerField(default=0)
    unavailable = models.PositiveIntegerField(default=0)
    # Expected from a supplier. Nothing consumes this automatically; receiving
    # stock against it is a staff action on the inventory screen.
    incoming = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    sort_order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["sort_order", "id"]
        constraints = [
            models.UniqueConstraint(fields=["product", "option_one", "option_two"], name="unique_product_options"),
            models.CheckConstraint(condition=Q(price_paise__gt=0), name="variant_positive_price"),
            # Unavailable units are a subset of what is on hand, never extra.
            models.CheckConstraint(condition=Q(unavailable__lte=F("stock_on_hand")), name="variant_unavailable_within_on_hand"),
        ]

    @property
    def option_label(self):
        return " · ".join(part for part in (self.option_one, self.option_two) if part)

    @property
    def committed(self):
        """Units sold but not yet shipped.

        Derived rather than stored so it can never disagree with the orders
        themselves. Querysets that need this for many rows should annotate with
        `Variant.committed_subquery()` instead, which costs one query rather
        than one per row.
        """
        if (annotated := getattr(self, "committed_units", None)) is not None:
            return annotated
        return OrderItem.objects.filter(
            variant=self, order__status__in=Order.UNFULFILLED_STATUSES,
        ).aggregate(total=models.Sum("quantity"))["total"] or 0

    @property
    def available(self):
        """What a shopper can actually buy."""
        return max(self.stock_on_hand - self.committed - self.unavailable, 0)

    @staticmethod
    def committed_subquery():
        """Committed units per variant, for annotating a list of them."""
        return models.Subquery(
            OrderItem.objects.filter(variant=models.OuterRef("pk"), order__status__in=Order.UNFULFILLED_STATUSES)
            .values("variant").annotate(total=models.Sum("quantity")).values("total"),
            output_field=models.IntegerField(),
        )

    def __str__(self):
        return f"{self.sku} · {self.option_label}" if self.option_label else self.sku


class StockMovement(models.Model):
    class Reason(models.TextChoices):
        RECEIVED = "received", "Received"
        CORRECTION = "correction", "Correction"
        DAMAGE = "damage", "Damage"
        # Puts units held as unavailable back on sale, the counterpart to DAMAGE.
        RELEASE = "release", "Released from unavailable"
        ORDER = "order", "Order shipped"
        CANCELLATION = "cancellation", "Order cancelled"
        RETURN = "return", "Return"

    variant = models.ForeignKey(Variant, related_name="movements", on_delete=models.PROTECT)
    delta = models.IntegerField()
    reason = models.CharField(max_length=20, choices=Reason.choices)
    note = models.CharField(max_length=250, blank=True)
    order = models.ForeignKey("Order", on_delete=models.PROTECT, null=True, blank=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        constraints = [models.CheckConstraint(condition=~Q(delta=0), name="stock_movement_nonzero")]


class DeliveryZone(models.Model):
    pincode = models.CharField(max_length=6, unique=True, validators=[pin_validator])
    is_active = models.BooleanField(default=True)
    cod_allowed = models.BooleanField(default=False)
    shipping_fee_paise = models.PositiveIntegerField(default=0)
    note = models.CharField(max_length=180, blank=True)

    def __str__(self):
        return self.pincode


class ShippingWeightRate(models.Model):
    """A delivery price for one weight band, as Shopify's weight-based rates work.

    Consumables are the reason this exists: filament and resin are bought by the
    kilogram, so one flat price per order either overcharges a single spool or
    undercharges a box of ten. A category with bands is priced from them, on the
    weight of that category's lines. A category without bands keeps the flat rate
    it always had, so only the ranges the owner sets up change.

    `category` empty makes the band a store-wide one, used by any category that
    has no table of its own.

    `max_grams` empty means "and over", which the heaviest band needs so there is
    no weight the table cannot price. A parcel heavier than every band falls back
    to the flat rate rather than shipping free.
    """

    category = models.ForeignKey(
        Category, null=True, blank=True, related_name="weight_rates", on_delete=models.CASCADE,
    )
    min_grams = models.PositiveIntegerField(default=0)
    max_grams = models.PositiveIntegerField(null=True, blank=True, default=None)
    # Null means the home state has no special price for this band, so the
    # rest-of-India price applies there too -- the same rule the flat rates and
    # the category rates already follow.
    home_state_fee_paise = models.PositiveIntegerField(null=True, blank=True, default=None)
    standard_fee_paise = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["category_id", "min_grams", "id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(max_grams__isnull=True) | Q(max_grams__gt=F("min_grams")),
                name="weight_rate_band_not_inverted",
            ),
        ]

    def covers(self, grams):
        """Whether a parcel of this weight falls in the band.

        The lower bound is inclusive and the upper exclusive, so neighbouring
        bands written as 0-1000 and 1000-5000 do not both claim exactly 1000 g.
        """
        return grams >= self.min_grams and (self.max_grams is None or grams < self.max_grams)

    def fee_paise_for_state(self, settings, state):
        if settings.is_home_state(state) and self.home_state_fee_paise is not None:
            return self.home_state_fee_paise
        return self.standard_fee_paise

    def __str__(self):
        upper = f"{self.max_grams} g" if self.max_grams is not None else "and over"
        return f"{self.category or 'All products'}: {self.min_grams} g - {upper}"


class StaffProfile(models.Model):
    """What one staff account may do.

    `permissions` holds the effective set. A role fills it in as a starting point
    and is kept only as a label, so ticking a box for one person never quietly
    changes anyone else who shares their role.
    """

    user = models.OneToOneField(settings.AUTH_USER_MODEL, related_name="staff_profile", on_delete=models.CASCADE)
    role = models.CharField(max_length=20, default="custom")
    permissions = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.user.get_username()} · {self.role}"


class StoreSettings(models.Model):
    """Single row. Checkout stays off until the owner confirms operating rules."""

    checkout_enabled = models.BooleanField(default=False)
    cod_enabled = models.BooleanField(default=False)
    tax_policy_confirmed = models.BooleanField(default=False)
    store_name = models.CharField(max_length=80, default="3D Evolution")
    standard_shipping_fee_paise = models.PositiveIntegerField(default=0)
    home_state = models.CharField(max_length=100, default="Tamil Nadu")
    home_state_shipping_fee_paise = models.PositiveIntegerField(null=True, blank=True, default=None)
    free_shipping_threshold_paise = models.PositiveIntegerField(default=0)
    contact_email = models.EmailField(blank=True)
    contact_phone = models.CharField(max_length=20, blank=True)
    gst_number = models.CharField(max_length=20, blank=True)
    return_policy = models.TextField(blank=True)
    privacy_policy = models.TextField(blank=True)
    terms = models.TextField(blank=True)
    # Dashboard sections the owner has switched off, by key. Storing what is
    # hidden rather than what is shown means a section added later is visible by
    # default instead of silently missing for everyone who saved before it existed.
    hidden_sections = models.JSONField(default=list, blank=True)

    @staticmethod
    def normalise_state(value):
        """Fold a typed state name so 'tamilnadu', 'TAMIL NADU' and 'Tamil-Nadu' match."""
        return "".join(ch for ch in (value or "").lower() if ch.isalnum())

    def is_home_state(self, state):
        return bool(state) and self.normalise_state(state) == self.normalise_state(self.home_state)

    def category_fee_paise_for_state(self, category, state):
        """This category's own rate for the delivery state, or None if it has none.

        Mirrors the store-wide rule: a null home-state rate falls through to the
        category's rest-of-India rate, and a category with neither set returns None
        so the caller can fall back to the store rate.
        """
        if category is None:
            return None
        if self.is_home_state(state) and category.home_state_shipping_fee_paise is not None:
            return category.home_state_shipping_fee_paise
        return category.standard_shipping_fee_paise

    def shipping_fee_paise_for_state(self, state):
        """Home-state rate when the delivery state matches, otherwise the rest-of-India rate.

        A null home-state rate means the owner has not set one, so the rest-of-India rate
        applies; an explicit 0 is a deliberate free home-state rate. An unknown or blank
        state also falls back to the rest-of-India rate, so a quote never under-charges
        before the customer has entered an address.
        """
        if self.is_home_state(state) and self.home_state_shipping_fee_paise is not None:
            return self.home_state_shipping_fee_paise
        return self.standard_shipping_fee_paise

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def current(cls):
        return cls.objects.get_or_create(pk=1)[0]

    def __str__(self):
        return "3D Evolution store settings"


class Customer(models.Model):
    """A shopper who has signed in with Google through Firebase.

    Identity is the Firebase UID, never the email: Google addresses can change,
    and matching on one would let a changed address orphan somebody's history.

    The mobile number is not part of signing in -- Google does not supply one --
    so it stays blank until the first order asks for it, and is kept afterwards
    to prefill the next checkout. Delivery and the WhatsApp notifications both
    read the number recorded on the order itself, not this one, because an
    address can be somebody else's.
    """

    firebase_uid = models.CharField(max_length=128, unique=True)
    email = models.EmailField()
    name = models.CharField(max_length=120, blank=True)
    photo_url = models.URLField(blank=True)
    # Last number this customer ordered to, for prefilling checkout.
    mobile = models.CharField(max_length=10, blank=True, validators=[phone_validator])
    created_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-last_seen_at", "id"]

    def __str__(self):
        return self.email or self.firebase_uid


class Order(models.Model):
    class Status(models.TextChoices):
        PLACED = "placed", "Placed"
        CONFIRMED = "confirmed", "Confirmed"
        PROCESSING = "processing", "Processing"
        ON_HOLD = "on_hold", "On hold"
        PACKED = "packed", "Packed"
        SHIPPED = "shipped", "Shipped"
        DELIVERED = "delivered", "Delivered"
        CANCELLED = "cancelled", "Cancelled"
        RETURNED = "returned", "Returned"
        REFUNDED = "refunded", "Refunded"

    # Sold, but the goods have not left the warehouse: these orders hold stock as
    # committed. Once an order ships the units leave `on hand` instead, and a
    # cancelled order commits nothing. The single definition of "committed",
    # used by Variant.committed and by every inventory figure.
    UNFULFILLED_STATUSES = (
        Status.PLACED, Status.CONFIRMED, Status.PROCESSING, Status.ON_HOLD, Status.PACKED,
    )

    class PaymentMethod(models.TextChoices):
        COD = "cod", "Cash on delivery"
        ONLINE = "online", "Online"
        # Recorded by staff when money arrived outside the store: bank transfer,
        # a UPI collection, or cash handed over. Never offered at checkout.
        MANUAL = "manual", "Manual payment"

    class PaymentStatus(models.TextChoices):
        COD_DUE = "cod_due", "COD due"
        PENDING = "pending", "Pending"
        PAID = "paid", "Paid"
        FAILED = "failed", "Failed"
        REFUNDED = "refunded", "Refunded"

    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    number = models.CharField(max_length=24, unique=True, editable=False)
    idempotency_key = models.UUIDField(unique=True)
    request_hash = models.CharField(max_length=64)
    # Null on the orders placed before sign-in was required. Those stay reachable
    # in the admin and on the Track order page by number and mobile; they are not
    # claimed retrospectively, so nobody inherits an order by reusing a number.
    customer = models.ForeignKey("Customer", null=True, blank=True, related_name="orders", on_delete=models.PROTECT)
    # The name on the delivery, which is not always the account holder's.
    guest_name = models.CharField(max_length=120)
    # Where the order confirmation is emailed. Copied from the account at
    # checkout rather than read through the relation, so a later change of
    # Google address cannot rewrite where an old receipt was sent.
    email = models.EmailField(blank=True)
    mobile = models.CharField(max_length=10, validators=[phone_validator])
    whatsapp_opt_in = models.BooleanField(default=False)
    whatsapp_opt_in_at = models.DateTimeField(null=True, blank=True)
    street_address = models.CharField(max_length=240)
    city = models.CharField(max_length=100)
    state = models.CharField(max_length=100)
    pincode = models.CharField(max_length=6, validators=[pin_validator])
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PLACED)
    payment_method = models.CharField(max_length=12, choices=PaymentMethod.choices)
    payment_status = models.CharField(max_length=12, choices=PaymentStatus.choices)
    paid_at = models.DateTimeField(null=True, blank=True)
    razorpay_order_id = models.CharField(max_length=100, blank=True, unique=True, null=True)
    razorpay_payment_id = models.CharField(max_length=100, blank=True)
    manual_payment_reference = models.CharField(max_length=120, blank=True)
    late_refund_id = models.CharField(max_length=100, blank=True)
    payment_expires_at = models.DateTimeField(null=True, blank=True)
    subtotal_paise = models.PositiveIntegerField()
    discount_paise = models.PositiveIntegerField(default=0)
    coupon_code = models.CharField(max_length=40, blank=True)
    shipping_paise = models.PositiveIntegerField()
    total_paise = models.PositiveIntegerField()
    tracking_number = models.CharField(max_length=120, blank=True)
    # Shipments booked by hand: the courier the parcel went out with. Blank when the
    # shipment came from a provider integration, which supplies its own name.
    courier = models.CharField(max_length=80, blank=True)
    icarry_shipment_id = models.CharField(max_length=100, blank=True)
    tracking_url = models.URLField(blank=True)
    staff_note = models.TextField(blank=True)
    archived_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["status", "created_at"]), models.Index(fields=["mobile", "created_at"])]

    def save(self, *args, **kwargs):
        if not self.number:
            self.number = f"YV-{str(self.public_id).replace('-', '')[:12].upper()}"
        super().save(*args, **kwargs)

    def __str__(self):
        return self.number


class OrderItem(models.Model):
    order = models.ForeignKey(Order, related_name="items", on_delete=models.PROTECT)
    variant = models.ForeignKey(Variant, on_delete=models.PROTECT)
    sku = models.CharField(max_length=80)
    name = models.CharField(max_length=180)
    option_one = models.CharField(max_length=60, blank=True)
    option_two = models.CharField(max_length=60, blank=True)
    unit_price_paise = models.PositiveIntegerField()
    quantity = models.PositiveSmallIntegerField(validators=[MinValueValidator(1), MaxValueValidator(10)])
    line_total_paise = models.PositiveIntegerField()

    @property
    def option_label(self):
        return " · ".join(part for part in (self.option_one, self.option_two) if part)

    def __str__(self):
        return f"{self.order.number} · {self.sku}"


class ReturnRequest(models.Model):
    class Status(models.TextChoices):
        REQUESTED = "requested", "Requested"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"
        RECEIVED = "received", "Received"
        REFUNDED = "refunded", "Refunded"

    order = models.OneToOneField(Order, related_name="return_request", on_delete=models.PROTECT)
    reason = models.TextField(max_length=1000)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.REQUESTED)
    staff_note = models.TextField(blank=True)
    razorpay_refund_id = models.CharField(max_length=100, blank=True)
    refund_status = models.CharField(max_length=20, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)


class NotificationEvent(models.Model):
    """Durable WhatsApp outbox; delivery is added when provider details are known."""
    order = models.ForeignKey(Order, related_name="notifications", on_delete=models.PROTECT)
    event_type = models.CharField(max_length=32)
    channel = models.CharField(max_length=16, default="whatsapp")
    status = models.CharField(max_length=16, default="pending")
    provider_reference = models.CharField(max_length=120, blank=True)
    error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["order", "event_type", "channel"], name="unique_order_notification")]
        ordering = ["-created_at"]


class Coupon(models.Model):
    class Kind(models.TextChoices):
        PERCENT = "percent", "Percentage"
        FIXED = "fixed", "Fixed amount"
        SHIPPING = "shipping", "Free shipping"

    code = models.CharField(max_length=40, unique=True)
    kind = models.CharField(max_length=10, choices=Kind.choices)
    value = models.PositiveIntegerField(default=0, help_text="Percentage points or paise")
    minimum_order_paise = models.PositiveIntegerField(default=0)
    starts_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    usage_limit = models.PositiveIntegerField(null=True, blank=True)
    times_used = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    products = models.ManyToManyField(Product, blank=True)
    categories = models.ManyToManyField(Category, blank=True)

    class Meta:
        # The staff list is paginated, and an unordered queryset lets rows repeat on
        # one page and vanish from another. Newest first, id as the tie-break.
        ordering = ["-id"]

    def __str__(self):
        return self.code


class HomeBanner(models.Model):
    class Placement(models.TextChoices):
        HERO = "hero", "Hero carousel"
        PROMO = "promo", "Promotional banner"

    class Slot(models.TextChoices):
        """Where a promotional banner sits on the homepage.

        Each value names the section the strip follows, so the list reads in
        page order in the admin and a banner can be moved between sections
        without touching any code. Ignored for hero slides.
        """

        LATEST = "latest", "After Latest products"
        CATEGORIES = "categories", "After Shop by category"
        HOT = "hot", "After Hot selling"
        BRANDS = "brands", "After Shop by brand"
        AFFORDABLE = "affordable", "After Printers under a price"
        SERVICES = "services", "After More than a shop"
        FEATURE = "feature", "After the TinkerX feature"
        FILAMENT = "filament", "After Filament shop"
        NUMBERS = "numbers", "After the figures band"
        PROMISES = "promises", "After Why buy from 3D Evolution"

    title = models.CharField(max_length=160)
    subtitle = models.CharField(max_length=240, blank=True)
    eyebrow = models.CharField(max_length=80, blank=True)
    button_label = models.CharField(max_length=40, default="Shop now")
    placement = models.CharField(max_length=12, choices=Placement.choices, default=Placement.HERO)
    section = models.CharField(max_length=16, choices=Slot.choices, default=Slot.CATEGORIES)
    image = models.ImageField(upload_to="banners/", blank=True)
    image_url = models.URLField(blank=True)
    link_url = models.CharField(max_length=240, blank=True)
    is_active = models.BooleanField(default=False)
    sort_order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["sort_order", "id"]

    def __str__(self):
        return self.title
