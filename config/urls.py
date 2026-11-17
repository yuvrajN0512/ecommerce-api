from django.conf import settings
from django.conf.urls.static import static
from django.views.static import serve
from django.contrib import admin
from django.urls import re_path, include, path
from rest_framework.routers import DefaultRouter

from store import views
from store import seo
from store import staff_auth
from store import customer_auth
from store.firebase_proxy import firebase_auth_handler

router = DefaultRouter()
router.register("products", views.StaffProductViewSet, basename="staff-products")
router.register("variants", views.StaffVariantViewSet, basename="staff-variants")
router.register("orders", views.StaffOrderViewSet, basename="staff-orders")
router.register("returns", views.StaffReturnViewSet, basename="staff-returns")
router.register("categories", views.StaffCategoryViewSet, basename="staff-categories")
router.register("coupons", views.StaffCouponViewSet, basename="staff-coupons")
router.register("brands", views.StaffBrandViewSet, basename="staff-brands")
router.register("blog", views.StaffBlogViewSet, basename="staff-blog")
router.register("pages", views.StaffServicePageViewSet, basename="staff-pages")
router.register("faqs", views.StaffFaqViewSet, basename="staff-faqs")
router.register("enquiries", views.StaffEnquiryViewSet, basename="staff-enquiries")
router.register("banners", views.StaffBannerViewSet, basename="staff-banners")
router.register("shipping-profiles", views.StaffShippingProfileViewSet, basename="staff-shipping-profiles")
router.register("shipping-zones", views.StaffShippingZoneViewSet, basename="staff-shipping-zones")
router.register("shipping-rates", views.StaffShippingRateViewSet, basename="staff-shipping-rates")
router.register("locations", views.StaffStoreLocationViewSet, basename="staff-locations")
router.register("packages", views.StaffShippingPackageViewSet, basename="staff-packages")
router.register("carriers", views.StaffShippingCarrierViewSet, basename="staff-carriers")
router.register("shipments", views.StaffShipmentViewSet, basename="staff-shipments")
router.register("delivery-estimates", views.StaffDeliveryEstimateViewSet, basename="staff-delivery-estimates")
router.register("holidays", views.StaffDeliveryHolidayViewSet, basename="staff-holidays")
router.register("pincodes", views.StaffPincodeViewSet, basename="staff-pincodes")

urlpatterns = [
    path("health/", views.health),
    path("robots.txt", seo.robots_txt),
    path("sitemap.xml", seo.sitemap_xml),
    path("api/v1/staff/session/", staff_auth.session),
    path("api/v1/staff/login/", staff_auth.sign_in),
    path("api/v1/staff/logout/", staff_auth.sign_out),
    # Customer sign-in. Separate from the staff session above: a shopper is a
    # Customer row, not a Django user, and has no admin reach at all.
    path("api/v1/account/session/", customer_auth.session),
    path("api/v1/account/login/", customer_auth.sign_in),
    path("api/v1/account/logout/", customer_auth.sign_out),
    path("api/v1/account/orders/", views.account_orders),
    # Firebase's sign-in handler, served from this origin so it is not
    # third-party to the storefront. Vite does the same in development; this is
    # the production half. Must come before the frontend catch-all below, which
    # would otherwise answer with the app shell.
    re_path(r"^__/(?P<path>(?:auth|firebase)/.*)$", firebase_auth_handler),
    path("admin/", admin.site.urls),
    path("api/v1/products/", views.ProductList.as_view()),
    path("api/v1/products/<slug:slug>/", views.ProductDetail.as_view()),
    path("api/v1/banners/", views.BannerList.as_view()),
    path("api/v1/locations/", views.public_locations),
    path("api/v1/brands/", views.BrandList.as_view()),
    path("api/v1/faqs/", views.FaqList.as_view()),
    path("api/v1/pages/", views.ServicePageList.as_view()),
    path("api/v1/blog/", views.BlogPostList.as_view()),
    path("api/v1/blog/<slug:slug>/", views.BlogPostDetail.as_view()),
    path("api/v1/categories/", views.CategoryPageList.as_view()),
    path("api/v1/categories/<slug:slug>/", views.CategoryPageDetail.as_view()),
    path("api/v1/checkout/quote/", views.checkout_quote),
    path("api/v1/orders/", views.checkout_order),
    path("api/v1/shipping/serviceability/", views.pincode_serviceability),
    path("api/v1/contact/", views.contact_message),
    path("api/v1/policies/", views.store_policies),
    path("api/v1/payments/razorpay/verify/", views.verify_razorpay_payment),
    path("api/v1/payments/razorpay/webhook/", views.razorpay_webhook),
    path("api/v1/returns/request/", views.request_return),
    path("api/v1/returns/status/", views.return_status),
    path("api/v1/notifications/whatsapp/webhook/", views.whatsapp_webhook),
    path("api/v1/staff/dashboard/", views.staff_dashboard),
    path("api/v1/staff/faq-section/", views.faq_section),
    path("api/v1/staff/blog-section/", views.blog_section),
    path("api/v1/staff/settings/", views.staff_settings),
    path("api/v1/staff/uploads/", views.staff_upload_image),
    path("api/v1/staff/permissions/", views.staff_permission_catalogue),
    path("api/v1/staff/members/", views.staff_members),
    path("api/v1/staff/members/<int:user_id>/", views.staff_member_detail),
    path("api/v1/staff/customers/", views.staff_customers),
    path("api/v1/staff/customers/<str:mobile>/", views.staff_customer_detail),
    path("api/v1/staff/stock-history/", views.staff_stock_history),
    path("api/v1/staff/inventory-summary/", views.staff_inventory_summary),
    path("api/v1/staff/shipping-report/", views.shipping_report),
    path("api/v1/staff/payment-summary/", views.staff_payment_summary),
    path("api/v1/staff/return-summary/", views.staff_return_summary),
    path("api/v1/staff/", include(router.urls)),
]
# Django stops serving uploaded files once DEBUG is off, which is right when a
# CDN or object store sits in front of them. On a small deployment there is no
# such thing, and without this every banner and product photograph 404s.
#
# `static()` cannot do it: that helper returns nothing at all when DEBUG is
# false, so the flag would look set and change nothing. The serve view has to
# be wired up directly.
if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
elif settings.SERVE_MEDIA:
    urlpatterns += [
        re_path(
            r"^%s(?P<path>.*)$" % settings.MEDIA_URL.lstrip("/"),
            serve,
            {"document_root": settings.MEDIA_ROOT},
        )
    ]


# The storefront's own routes. /shop, /product/... and /staff are resolved in
# the browser, so anything not claimed above has to return the app's shell or a
# refresh on those pages gives a 404. API, admin, static and media are excluded
# by the pattern so a genuine miss there still reports as one.
#
# The shell is rewritten per page with that page's title, description and
# structured data (see store/seo.py), and answers 404 where nothing lives.
if settings.SERVE_FRONTEND:
    urlpatterns += [
        re_path(r"^(?!api/|admin/|static/|media/).*$", seo.frontend_shell),
    ]
