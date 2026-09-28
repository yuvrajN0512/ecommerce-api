from django.contrib import admin

from .models import Category, Collection, Coupon, HomeBanner, NotificationEvent, Order, OrderItem, Product, ReturnRequest, StockMovement, StoreSettings, Variant


@admin.register(NotificationEvent)
class NotificationEventAdmin(admin.ModelAdmin):
    list_display = ("order", "event_type", "channel", "status", "created_at")
    list_filter = ("event_type", "status", "channel")
    search_fields = ("order__number", "order__mobile")
    readonly_fields = ("order", "event_type", "channel", "status", "provider_reference", "error", "created_at", "updated_at")

admin.site.site_header = "3D Evolution Store Admin"
admin.site.site_title = "3D Evolution Admin"
admin.site.index_title = "Store operations"


class VariantInline(admin.TabularInline):
    model = Variant
    extra = 0
    fields = ("sku", "option_one", "option_two", "color_hex", "image_url", "price_paise", "stock_on_hand", "is_active")
    readonly_fields = ("stock_on_hand",)


@admin.register(Product)
class ProductAdmin(admin.ModelAdmin):
    list_display = ("name", "category", "category", "status", "featured", "updated_at")
    list_filter = ("category", "status", "featured", "brand")
    search_fields = ("name", "slug", "variants__sku")
    prepopulated_fields = {"slug": ("name",)}
    inlines = [VariantInline]


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ("name", "parent", "slug", "is_active", "sort_order")
    list_filter = ("is_active",)
    search_fields = ("name", "slug")
    prepopulated_fields = {"slug": ("name",)}


@admin.register(Coupon)
class CouponAdmin(admin.ModelAdmin):
    list_display = ("code", "kind", "value", "minimum_order_paise", "times_used", "usage_limit", "expires_at", "is_active")
    list_filter = ("kind", "is_active")
    filter_horizontal = ("products", "categories")
    readonly_fields = ("times_used",)


@admin.register(HomeBanner)
class HomeBannerAdmin(admin.ModelAdmin):
    list_display = ("title", "is_active", "sort_order")
    list_filter = ("is_active",)


@admin.register(Variant)
class VariantAdmin(admin.ModelAdmin):
    list_display = ("sku", "product", "option_one", "option_two", "color_hex", "price_paise", "stock_on_hand", "is_active")
    list_filter = ("is_active", "product__category")
    search_fields = ("sku", "product__name")
    readonly_fields = ("stock_on_hand",)


@admin.register(Collection)
class CollectionAdmin(admin.ModelAdmin):
    list_display = ("title", "slug", "is_active", "sort_order")
    list_filter = ("is_active",)
    filter_horizontal = ("products",)


class OrderItemInline(admin.TabularInline):
    model = OrderItem
    extra = 0
    can_delete = False
    readonly_fields = ("variant", "sku", "name", "option_one", "option_two", "unit_price_paise", "quantity", "line_total_paise")


@admin.register(ReturnRequest)
class ReturnRequestAdmin(admin.ModelAdmin):
    list_display = ("order", "status", "refund_status", "created_at")
    list_filter = ("status", "refund_status")
    search_fields = ("order__number", "order__mobile")
    readonly_fields = ("order", "reason", "razorpay_refund_id", "refund_status", "created_at", "updated_at")

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    list_display = ("number", "guest_name", "mobile", "status", "payment_method", "payment_status", "total_paise", "created_at")
    list_filter = ("status", "payment_method", "payment_status", "created_at")
    search_fields = ("number", "mobile", "guest_name", "tracking_number")
    readonly_fields = ("public_id", "number", "idempotency_key", "request_hash", "guest_name", "mobile", "street_address", "city", "state", "pincode", "status", "payment_method", "payment_status", "subtotal_paise", "shipping_paise", "total_paise", "tracking_number", "staff_note", "created_at", "updated_at")
    inlines = [OrderItemInline]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(StockMovement)
class StockMovementAdmin(admin.ModelAdmin):
    list_display = ("created_at", "variant", "delta", "reason", "order", "actor")
    list_filter = ("reason", "created_at")
    search_fields = ("variant__sku", "order__number")
    readonly_fields = ("variant", "delta", "reason", "note", "order", "actor", "created_at")

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(StoreSettings)
class StoreSettingsAdmin(admin.ModelAdmin):
    list_display = ("store_name", "checkout_enabled", "cod_enabled", "tax_policy_confirmed")

    def has_add_permission(self, request):
        return not StoreSettings.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False
