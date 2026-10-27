from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import URLValidator
from django.db.models import Q
from rest_framework import serializers

from .models import BlogPost, Brand, Category, ContactMessage, Coupon, FaqEntry, HomeBanner, Order, OrderItem, Product, ReturnRequest, ServicePage, ShippingWeightRate, StoreSettings, Variant


class PublicProductSerializer(serializers.ModelSerializer):
    id = serializers.CharField(source="slug", read_only=True)
    price = serializers.SerializerMethodField()
    image = serializers.SerializerMethodField()
    options = serializers.SerializerMethodField()
    gallery = serializers.SerializerMethodField()
    in_stock = serializers.SerializerMethodField()
    compare_at = serializers.SerializerMethodField()

    class Meta:
        model = Product
        fields = ["id", "name", "category", "brand", "price", "compare_at", "image", "gallery",
                  "options", "option_one_name", "option_two_name",
                  "in_stock", "is_preorder", "featured", "show_in_latest", "tags", "description", "show_in_affordable"]

    def get_price(self, product):
        prices = [v.price_paise for v in product.variants.all() if v.is_active]
        return min(prices) / 100 if prices else 0

    def get_image(self, product):
        # a same-origin path, for the reason given on PublicBannerSerializer
        return product.image.url if product.image else product.image_url

    def get_compare_at(self, product):
        """The struck-through price, only when it is genuinely higher."""
        prices = [v.price_paise for v in product.variants.all() if v.is_active]
        compare = [v.compare_at_paise for v in product.variants.all() if v.is_active and v.compare_at_paise]
        if not prices or not compare:
            return None
        best = max(compare)
        return best / 100 if best > min(prices) else None

    def get_gallery(self, product):
        return product.gallery_urls or []

    def get_in_stock(self, product):
        # `available`, not on hand: units committed to an unshipped order are
        # still in the warehouse but are already sold, and damaged units are
        # on hand too. Testing on hand here would keep a sold-out product
        # looking buyable until the parcel physically left.
        return any(v.is_active and v.available > 0 for v in product.variants.all())

    def get_options(self, product):
        """Every buyable choice, with its own price and availability.

        The id is the SKU, which is unique per variant. It used to be
        `option_one or sku`, which was safe only while every product had a
        single unlabelled variant: once one product carries a size and a
        colour, several variants share an option_one and the id stops
        identifying a row. Every id published so far was already a SKU, so
        nothing a customer is holding in their bag changes meaning.
        """
        return [{
            "id": v.sku,
            "label": v.option_label or product.name,
            "option_one": v.option_one,
            "option_two": v.option_two,
            "color_hex": v.color_hex,
            "image": v.image_url,
            "gallery": v.gallery_urls or [],
            "price": v.price_paise / 100,
            "in_stock": v.available > 0,
            "sku": v.sku,
        } for v in product.variants.all() if v.is_active]


class StoredMediaURLField(serializers.CharField):
    """A picture or video address: a link, or a file uploaded through the admin.

    `image_url` is a `URLField` on the model, so DRF validated every value as a
    full URL. The upload endpoint returns a stored path (`/media/banners/x.jpg`),
    which meant browsing for a file uploaded it and then the save was refused
    with "Enter a valid URL" — in the banner, product and category editors alike. A stored path under MEDIA_URL is accepted here; anything else
    still has to be a real http(s) address.
    """

    def __init__(self, **kwargs):
        kwargs.setdefault("required", False)
        kwargs.setdefault("allow_blank", True)
        kwargs.setdefault("max_length", 500)
        super().__init__(**kwargs)

    def run_validation(self, data=serializers.empty):
        value = super().run_validation(data)
        text = (value or "").strip()
        if not text:
            return ""
        media = settings.MEDIA_URL if settings.MEDIA_URL.startswith("/") else f"/{settings.MEDIA_URL}"
        if text.startswith(media):
            return text
        # A same-origin path, such as the `/images/banners/...` artwork shipped
        # with the frontend. Only MEDIA_URL used to be allowed, so every seeded
        # banner was unsaveable: opening one in the admin and pressing Save came
        # back "Enter a link starting with http:// or https://" for a field the
        # owner had not touched.
        #
        # `//evil.com` is protocol-relative and points off-site, so it is not a
        # path and stays refused; `javascript:` never starts with "/" at all.
        if text.startswith("/") and not text.startswith("//"):
            return text
        try:
            URLValidator(schemes=["http", "https"])(text)
        except DjangoValidationError:
            raise serializers.ValidationError(
                "Enter a link starting with http:// or https://, or upload a file."
            )
        return text


class PublicBannerSerializer(serializers.ModelSerializer):
    image = serializers.SerializerMethodField()

    class Meta:
        model = HomeBanner
        fields = ["title", "subtitle", "eyebrow", "button_label", "placement", "section", "image", "link_url"]

    def get_image(self, banner):
        # A same-origin path, not an absolute one. `build_absolute_uri` pins the
        # URL to the host Django was reached on, which is 127.0.0.1 in dev: the
        # image then loads only in a browser on this machine and 404s on a phone
        # or any other device on the network. The dev server proxies /media and
        # in production the same host serves it, so a path works everywhere.
        return banner.image.url if banner.image else banner.image_url


class PublicCategorySerializer(serializers.ModelSerializer):
    products = serializers.SerializerMethodField()

    class Meta:
        model = Category
        fields = ["id", "name", "slug", "parent", "brand_filter", "description", "headline", "image_url", "eyebrow", "seo_title", "seo_description", "show_in_navigation", "products"]

    def get_products(self, category):
        if category.parent_id and category.brand_filter:
            return list(
                Product.objects.filter(status=Product.Status.ACTIVE)
                .filter(Q(category_ref=category) | Q(category_ref_id=category.parent_id, brand=category.brand_filter))
                .values_list("slug", flat=True)
            )
        return list(category.products.filter(status=Product.Status.ACTIVE).values_list("slug", flat=True))


class LineInputSerializer(serializers.Serializer):
    productId = serializers.SlugField()
    option = serializers.CharField(max_length=60, allow_blank=True)
    quantity = serializers.IntegerField(min_value=1, max_value=10)


class QuoteInputSerializer(serializers.Serializer):
    items = LineInputSerializer(many=True, allow_empty=False)
    # A price needs the state and nothing else, so the bag quotes without a PIN.
    # An order still carries one -- PlaceOrderSerializer below makes it required
    # again, because the parcel has to be addressed even though it is not priced
    # from the PIN.
    pincode = serializers.RegexField(r"^[0-9]{6}$", required=False, allow_blank=True, error_messages={"invalid": "Enter exactly six digits."})
    state = serializers.CharField(max_length=100, required=False, allow_blank=True)
    coupon_code = serializers.CharField(max_length=40, required=False, allow_blank=True)


class PlaceOrderSerializer(QuoteInputSerializer):
    name = serializers.CharField(max_length=120)
    phone = serializers.RegexField(r"^[0-9]{10}$", error_messages={"invalid": "Enter a 10-digit mobile number."})
    address = serializers.CharField(max_length=240)
    city = serializers.CharField(max_length=100)
    state = serializers.CharField(max_length=100)
    pincode = serializers.RegexField(r"^[0-9]{6}$", error_messages={"invalid": "Enter exactly six digits."})
    payment_method = serializers.ChoiceField(choices=Order.PaymentMethod.choices)
    whatsapp_opt_in = serializers.BooleanField(required=False, default=False)


class AdminVariantSerializer(serializers.ModelSerializer):
    # Same reason as the product, banner and category editors: a photograph
    # uploaded for a colourway comes back as a stored path, and the plain
    # URLField refused it with "Enter a valid URL" when the variant was saved.
    image_url = StoredMediaURLField()
    product_name = serializers.CharField(source="product.name", read_only=True)
    product_brand = serializers.CharField(source="product.brand", read_only=True)
    product_image = serializers.ImageField(source="product.image", read_only=True)
    product_image_url = serializers.URLField(source="product.image_url", read_only=True)
    category = serializers.CharField(source="product.category", read_only=True)
    # The two derived states. Read-only because they are never stored: committed
    # belongs to the orders and available falls out of the other three.
    committed = serializers.IntegerField(read_only=True)
    available = serializers.IntegerField(read_only=True)

    class Meta:
        model = Variant
        fields = ["id", "product", "product_name", "product_brand", "product_image", "product_image_url", "category", "sku", "option_one", "option_two", "color_hex", "image_url", "gallery_urls", "price_paise", "compare_at_paise", "weight_grams", "length_cm", "width_cm", "height_cm", "stock_on_hand", "unavailable", "incoming", "committed", "available", "is_active", "sort_order"]
        # Quantities move only through the inventory screen's adjustments, which
        # record a StockMovement; a plain PATCH would change stock with no trail.
        read_only_fields = ["stock_on_hand", "unavailable", "incoming"]


class AdminProductSerializer(serializers.ModelSerializer):
    image_url = StoredMediaURLField()
    variants = AdminVariantSerializer(many=True, read_only=True)

    class Meta:
        model = Product
        fields = ["id", "slug", "name", "category", "category_ref", "description", "brand", "brand_ref", "tags", "seo_title", "seo_description", "image", "image_url", "gallery_urls", "option_one_name", "option_two_name", "status", "featured", "show_in_latest", "show_in_affordable", "is_preorder", "variants", "created_at", "updated_at"]
        read_only_fields = ["created_at", "updated_at"]

    def validate(self, attrs):
        """Keep the written brand in step with the chosen one.

        `brand` is the text the storefront filters, searches and displays; the
        editor now picks a `brand_ref` instead of typing it. Copying the name
        across on save means neither can drift, and a product moved to another
        maker does not keep the old name on the shelf. A product that still
        carries only typed text is left exactly as it is.
        """
        if "brand_ref" in attrs:
            attrs["brand"] = attrs["brand_ref"].name if attrs["brand_ref"] else ""
        return attrs



class AdminWeightRateSerializer(serializers.ModelSerializer):
    category_name = serializers.CharField(source="category.name", read_only=True)

    class Meta:
        model = ShippingWeightRate
        fields = ["id", "category", "category_name", "min_grams", "max_grams",
                  "home_state_fee_paise", "standard_fee_paise"]

    def validate(self, attrs):
        """Refuse a band that cannot price anything, or that fights its neighbours.

        Overlapping bands would make the fee depend on which row happened to be
        read first, so they are rejected rather than resolved silently.
        """
        def value(name):
            if name in attrs:
                return attrs[name]
            return getattr(self.instance, name, None)

        minimum, maximum = value("min_grams") or 0, value("max_grams")
        if maximum is not None and maximum <= minimum:
            raise serializers.ValidationError({"max_grams": "The upper weight must be above the lower one."})
        category = value("category")
        siblings = ShippingWeightRate.objects.filter(category=category)
        if self.instance:
            siblings = siblings.exclude(pk=self.instance.pk)
        for other in siblings:
            starts_before_other_ends = other.max_grams is None or minimum < other.max_grams
            ends_after_other_starts = maximum is None or maximum > other.min_grams
            if starts_before_other_ends and ends_after_other_starts:
                raise serializers.ValidationError({"min_grams": f"This overlaps the band {other.min_grams} g and up."})
        return attrs


class AdminSettingsSerializer(serializers.ModelSerializer):
    class Meta:
        model = StoreSettings
        fields = ["checkout_enabled", "manual_payment_enabled", "tax_policy_confirmed", "store_name", "standard_shipping_fee_paise", "home_state", "home_state_shipping_fee_paise", "free_shipping_threshold_paise", "contact_email", "contact_phone", "whatsapp_number", "whatsapp_message", "map_url", "gst_number", "footer_tagline", "store_address", "footer_payment_note", "faq_eyebrow", "faq_heading", "faq_intro", "faq_button_label", "faq_button_url", "blog_eyebrow", "blog_heading", "blog_intro", "blog_hero_url", "return_policy", "shipping_policy", "privacy_policy", "terms", "hidden_sections"]


class StockAdjustmentSerializer(serializers.Serializer):
    delta = serializers.IntegerField()
    reason = serializers.ChoiceField(choices=[("received", "Received"), ("correction", "Correction"), ("damage", "Damage"), ("release", "Released from unavailable"), ("return", "Return")])
    note = serializers.CharField(max_length=250)

    def validate_delta(self, value):
        if value == 0:
            raise serializers.ValidationError("Adjustment must be non-zero.")
        return value

    def validate(self, attrs):
        reason, delta = attrs["reason"], attrs["delta"]
        if reason in {"received", "return"} and delta < 0:
            raise serializers.ValidationError({"delta": "Receiving and return restocks must add units."})
        if reason == "damage" and delta > 0:
            raise serializers.ValidationError({"delta": "Damaged stock must remove units."})
        if reason == "release" and delta < 0:
            raise serializers.ValidationError({"delta": "Releasing held stock must add units back."})
        return attrs


class OrderItemSerializer(serializers.ModelSerializer):
    class Meta:
        model = OrderItem
        fields = ["sku", "name", "option_one", "option_two", "unit_price_paise", "quantity", "line_total_paise"]


class AdminOrderSerializer(serializers.ModelSerializer):
    items = OrderItemSerializer(many=True, read_only=True)
    return_status = serializers.SerializerMethodField()
    return_request_id = serializers.SerializerMethodField()

    def get_return_status(self, obj):
        request = getattr(obj, "return_request", None)
        return request.status if request else None

    def get_return_request_id(self, obj):
        request = getattr(obj, "return_request", None)
        return request.id if request else None

    class Meta:
        model = Order
        fields = ["id", "public_id", "number", "guest_name", "mobile", "street_address", "city", "state", "pincode", "status", "payment_method", "payment_status", "subtotal_paise", "discount_paise", "coupon_code", "shipping_paise", "total_paise", "razorpay_order_id", "razorpay_payment_id", "manual_payment_reference", "late_refund_id", "payment_expires_at", "paid_at", "courier", "tracking_number", "tracking_url", "staff_note", "archived_at", "return_status", "return_request_id", "created_at", "updated_at", "items"]
        read_only_fields = ["id", "public_id", "number", "guest_name", "mobile", "street_address", "city", "state", "pincode", "payment_method", "payment_status", "subtotal_paise", "discount_paise", "coupon_code", "shipping_paise", "total_paise", "paid_at", "created_at", "updated_at", "items"]


class AdminReturnSerializer(serializers.ModelSerializer):
    order_number = serializers.CharField(source="order.number", read_only=True)
    customer_name = serializers.CharField(source="order.guest_name", read_only=True)
    payment_method = serializers.CharField(source="order.payment_method", read_only=True)
    customer_mobile = serializers.CharField(source="order.mobile", read_only=True)
    order_total_paise = serializers.IntegerField(source="order.total_paise", read_only=True)
    order_status = serializers.CharField(source="order.status", read_only=True)
    order_created_at = serializers.DateTimeField(source="order.created_at", read_only=True)
    tracking_number = serializers.CharField(source="order.tracking_number", read_only=True)
    order_items = serializers.SerializerMethodField()

    def get_order_items(self, obj):
        return [{"name": item.name, "sku": item.sku, "option": item.option_one, "quantity": item.quantity} for item in obj.order.items.all()]

    class Meta:
        model = ReturnRequest
        fields = ["id", "order", "order_number", "customer_name", "customer_mobile", "order_total_paise", "order_status", "order_created_at", "tracking_number", "order_items", "payment_method", "reason", "status", "staff_note", "razorpay_refund_id", "refund_status", "created_at", "updated_at"]
        read_only_fields = fields


class AdminCategorySerializer(serializers.ModelSerializer):
    image_url = StoredMediaURLField()
    # Annotated on the viewset's queryset, so the list costs one query rather
    # than two per row. Named `*_count` to match what the annotation provides.
    product_count = serializers.IntegerField(read_only=True)
    child_count = serializers.IntegerField(read_only=True)

    class Meta:
        model = Category
        fields = "__all__"

    def validate_parent(self, value):
        if self.instance and value:
            cursor = value
            while cursor:
                if cursor.pk == self.instance.pk:
                    raise serializers.ValidationError("A category cannot contain itself.")
                cursor = cursor.parent
        return value


class PublicBrandSerializer(serializers.ModelSerializer):
    class Meta:
        model = Brand
        fields = ["name", "slug", "description", "logo_url", "ink", "wash", "match_family", "show_in_wall"]


class AdminBrandSerializer(serializers.ModelSerializer):
    logo_url = StoredMediaURLField()
    # Annotated on the viewset's queryset, so the list costs one query rather
    # than two per row, and matches what `destroy` refuses on.
    product_count = serializers.IntegerField(read_only=True)

    class Meta:
        model = Brand
        fields = "__all__"


class ContactMessageSerializer(serializers.ModelSerializer):
    """What the storefront's contact form may send.

    Status and the staff note are the shop's side of the record, so they are
    not on this serializer at all rather than merely read-only: a field absent
    here cannot be set by a stranger even if the model gains a default later.
    """

    class Meta:
        model = ContactMessage
        fields = ["name", "mobile", "email", "subject", "message"]

    def validate_name(self, value):
        if not value.strip():
            raise serializers.ValidationError("Tell us who to reply to.")
        return value.strip()

    def validate_message(self, value):
        # A handful of characters is someone testing the form, not an enquiry
        # the shop can act on.
        if len(value.strip()) < 10:
            raise serializers.ValidationError("Tell us a little more so we can answer properly.")
        return value.strip()


class AdminContactMessageSerializer(serializers.ModelSerializer):
    subject_label = serializers.CharField(source="get_subject_display", read_only=True)

    class Meta:
        model = ContactMessage
        fields = ["id", "name", "mobile", "email", "subject", "subject_label", "message",
                  "status", "staff_note", "created_at", "updated_at"]
        # The enquiry is what the sender wrote. Staff answer it, they do not edit it.
        read_only_fields = ["name", "mobile", "email", "subject", "message", "created_at", "updated_at"]


class PublicBlogPostSerializer(serializers.ModelSerializer):
    class Meta:
        model = BlogPost
        fields = ["title", "slug", "excerpt", "body", "image_url", "author", "tags",
                  "seo_title", "seo_description", "published_at"]


class AdminBlogPostSerializer(serializers.ModelSerializer):
    image_url = StoredMediaURLField()

    class Meta:
        model = BlogPost
        fields = "__all__"
        read_only_fields = ["created_at", "updated_at"]

    def validate_slug(self, value):
        if not value.strip():
            raise serializers.ValidationError("A post needs a handle for its address.")
        return value.strip()


class PublicFaqSerializer(serializers.ModelSerializer):
    class Meta:
        model = FaqEntry
        fields = ["question", "answer"]


class AdminFaqSerializer(serializers.ModelSerializer):
    class Meta:
        model = FaqEntry
        fields = "__all__"
        read_only_fields = ["created_at", "updated_at"]

    def validate_question(self, value):
        if not value.strip():
            raise serializers.ValidationError("A question needs wording.")
        return value.strip()

    def validate_answer(self, value):
        if not value.strip():
            raise serializers.ValidationError("An unanswered question helps nobody.")
        return value.strip()


class AdminCouponSerializer(serializers.ModelSerializer):
    class Meta:
        model = Coupon
        fields = "__all__"
        read_only_fields = ["times_used"]

    def validate(self, attrs):
        kind = attrs.get("kind", getattr(self.instance, "kind", None))
        value = attrs.get("value", getattr(self.instance, "value", 0))
        if kind == Coupon.Kind.PERCENT and not 1 <= value <= 100:
            raise serializers.ValidationError({"value": "Percentage must be from 1 to 100."})
        if kind == Coupon.Kind.FIXED and value < 1:
            raise serializers.ValidationError({"value": "Fixed discount must be positive paise."})
        starts_at = attrs.get("starts_at", getattr(self.instance, "starts_at", None))
        expires_at = attrs.get("expires_at", getattr(self.instance, "expires_at", None))
        if starts_at and expires_at and expires_at <= starts_at:
            raise serializers.ValidationError({"expires_at": "End date must be after the start date."})
        return attrs


class AdminBannerSerializer(serializers.ModelSerializer):
    image_url = StoredMediaURLField()
    class Meta:
        model = HomeBanner
        fields = "__all__"

    def validate(self, attrs):
        placement = attrs.get("placement", getattr(self.instance, "placement", HomeBanner.Placement.HERO))
        image = attrs.get("image", getattr(self.instance, "image", None))
        image_url = attrs.get("image_url", getattr(self.instance, "image_url", ""))
        if placement != HomeBanner.Placement.OFFER and not image and not image_url:
            raise serializers.ValidationError({"image_url": "Add an uploaded image or image URL before saving."})
        return attrs


def _media_url(value, field):
    """Run one string through the same rule StoredMediaURLField applies.

    The block pictures live inside a JSON list rather than in a model field, so
    they cannot be a serializer field of their own. Routing them through the
    field keeps one definition of what counts as an acceptable address: a path
    under MEDIA_URL, a same-origin path, or a real http(s) link.
    """
    try:
        return StoredMediaURLField().run_validation(value or "")
    except serializers.ValidationError as error:
        raise serializers.ValidationError({field: error.detail})


def _lines(value, field, limit=12, length=240):
    """A bullet list: strings, trimmed, blanks dropped."""
    if value in (None, ""):
        return []
    if not isinstance(value, list):
        raise serializers.ValidationError({field: "Send a list of lines."})
    out = []
    for item in value:
        if not isinstance(item, str):
            raise serializers.ValidationError({field: "Each line must be text."})
        text = item.strip()
        if not text:
            continue
        if len(text) > length:
            raise serializers.ValidationError({field: f"Keep each line under {length} characters."})
        out.append(text)
    if len(out) > limit:
        raise serializers.ValidationError({field: f"Up to {limit} lines."})
    return out


class PublicServicePageSerializer(serializers.ModelSerializer):
    """One service or support page, shaped the way the storefront draws it.

    The hero and the notes are nested rather than flat because that is how the
    page reads them; keeping the shape here means the component needs no
    translation step and a new field is added in one place.
    """

    path = serializers.CharField(read_only=True)
    hero = serializers.SerializerMethodField()
    notes = serializers.SerializerMethodField()

    class Meta:
        model = ServicePage
        fields = ["menu", "slug", "path", "nav_label", "title", "eyebrow", "intro",
                  "hero", "points", "blocks", "notes", "contact_heading", "contact_body",
                  "contact_email", "contact_phone", "contact_address", "contact_map_url",
                  "seo_title", "seo_description"]

    def get_hero(self, page):
        return {"image": page.hero_image_url, "alt": page.hero_alt, "kicker": page.hero_kicker}

    def get_notes(self, page):
        return {"heading": page.notes_heading, "items": page.notes or []}


class AdminServicePageSerializer(serializers.ModelSerializer):
    hero_image_url = StoredMediaURLField()

    class Meta:
        model = ServicePage
        fields = "__all__"
        read_only_fields = ["created_at", "updated_at"]

    def validate_slug(self, value):
        text = (value or "").strip()
        if not text:
            raise serializers.ValidationError("A page needs a handle for its address.")
        return text

    def validate_title(self, value):
        text = (value or "").strip()
        if not text:
            raise serializers.ValidationError("A page needs a title.")
        return text

    def validate_points(self, value):
        return _lines(value, "points")

    def validate_notes(self, value):
        """The closing grid: a heading and a line or two, no picture."""
        if value in (None, ""):
            return []
        if not isinstance(value, list):
            raise serializers.ValidationError("Send a list of notes.")
        if len(value) > 8:
            raise serializers.ValidationError("Up to 8 notes.")
        out = []
        for note in value:
            if not isinstance(note, dict):
                raise serializers.ValidationError("Each note needs a heading and a body.")
            heading = str(note.get("heading", "")).strip()
            body = str(note.get("body", "")).strip()
            if not heading and not body:
                continue
            if not heading:
                raise serializers.ValidationError("Each note needs a heading.")
            out.append({"heading": heading[:120], "body": body[:400]})
        return out

    def validate_blocks(self, value):
        """The alternating photo-and-text rows down the page.

        Unknown keys are dropped rather than stored: whatever the admin sends is
        read straight back out to the storefront, so the stored shape is held to
        exactly the five fields the page draws.
        """
        if value in (None, ""):
            return []
        if not isinstance(value, list):
            raise serializers.ValidationError("Send a list of sections.")
        if len(value) > 10:
            raise serializers.ValidationError("Up to 10 sections on a page.")
        out = []
        for index, block in enumerate(value, start=1):
            if not isinstance(block, dict):
                raise serializers.ValidationError(f"Section {index} is not filled in.")
            heading = str(block.get("heading", "")).strip()
            body = str(block.get("body", "")).strip()
            image = _media_url(block.get("image", ""), f"blocks[{index}].image")
            if not heading and not body and not image:
                continue
            if not heading:
                raise serializers.ValidationError(f"Section {index} needs a heading.")
            out.append({
                "heading": heading[:160],
                "body": body[:1600],
                "points": _lines(block.get("points"), f"blocks[{index}].points", limit=8),
                "image": image,
                "alt": str(block.get("alt", "")).strip()[:200],
            })
        return out

    def validate(self, attrs):
        """A published page has to be worth landing on.

        Checked here rather than in the model so the admin can keep an unfinished
        page as a draft indefinitely, and is only held to this on the way live.
        """
        status = attrs.get("status", getattr(self.instance, "status", ServicePage.Status.DRAFT))
        if status == ServicePage.Status.PUBLISHED:
            intro = attrs.get("intro", getattr(self.instance, "intro", ""))
            if not (intro or "").strip():
                raise serializers.ValidationError(
                    {"intro": "A published page needs an intro line. Save it as a draft until it has one."})
        return attrs
