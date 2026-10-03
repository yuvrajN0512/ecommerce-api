"""Staff permissions, grouped the way Shopify groups them.

Every permission here corresponds to something this admin can actually do, so a
granted permission is a real capability and a withheld one really is refused.
The catalogue is the single source of truth: the API serves it to the admin so
the settings screen never drifts from what the server enforces.
"""

from rest_framework.permissions import BasePermission

# group key, group label, [(permission, label, help)]
CATALOGUE = [
    ("orders", "Orders", [
        ("orders.view", "View orders", "See orders, customers on them and delivery addresses."),
        ("orders.edit", "Edit and fulfil orders", "Move orders through confirmed, packed, shipped and delivered."),
        ("orders.cancel", "Cancel orders", "Cancel an order and return its stock."),
        ("orders.capture_payment", "Capture payments", "Record COD collection and manual payments, and confirm online captures."),
        ("orders.refund", "Refund and manage returns", "Approve returns, receive items and issue refunds."),
        ("orders.print", "Print order summaries", "Open and print order summaries."),
    ]),
    ("products", "Products", [
        ("products.view", "View products", "See the catalogue, prices and stock."),
        ("products.edit", "Create and edit products", "Add products, edit details, prices and photos."),
        ("products.delete", "Archive products", "Remove products from sale."),
        ("inventory.adjust", "Adjust inventory", "Change stock on hand and record the reason."),
        ("categories.manage", "Manage categories", "Create and organise the category tree."),
        ("brands.manage", "Manage brands", "Add makers, their logos and how they show on the storefront."),
    ]),
    ("customers", "Customers", [
        ("customers.view", "View customers", "See guest order history, spending and contact details."),
        ("enquiries.manage", "Answer enquiries", "Read messages sent from the contact page and mark them answered."),
    ]),
    ("discounts", "Discounts", [
        ("discounts.manage", "Manage discounts", "Create, pause and delete discount codes."),
    ]),
    ("content", "Content", [
        ("content.manage", "Manage content", "Edit homepage banners, category landing pages, and the service and support pages."),
        ("blog.manage", "Manage the blog", "Write, publish and remove blog posts."),
    ]),
    ("shipping", "Shipping and delivery", [
        ("shipping.book", "Book shipments", "Book couriers and record tracking numbers."),
        ("shipping.rates", "Edit delivery rates", "Change what delivery costs by state, and free shipping."),
    ]),
    ("settings", "Settings", [
        ("reports.view", "View reports", "See the home dashboard, sales figures and reports."),
        ("settings.manage", "Manage store settings", "Checkout rules, payment options, store details and policies."),
        ("staff.manage", "Manage staff and permissions", "Add staff, change roles and grant permissions."),
    ]),
]

ALL_PERMISSIONS = [code for _, _, items in CATALOGUE for code, _, _ in items]

ROLES = {
    "owner": ("Owner", "Everything, including staff and settings.", ALL_PERMISSIONS),
    "manager": ("Manager", "Runs the store day to day, without staff or store settings.", [
        "orders.view", "orders.edit", "orders.cancel", "orders.capture_payment", "orders.refund", "orders.print",
        "products.view", "products.edit", "inventory.adjust", "categories.manage", "brands.manage",
        "customers.view", "enquiries.manage", "discounts.manage", "content.manage", "blog.manage", "shipping.book", "reports.view",
    ]),
    "fulfilment": ("Fulfilment staff", "Prepares and ships orders. No money, no catalogue edits.", [
        "orders.view", "orders.edit", "orders.print", "products.view", "inventory.adjust", "shipping.book",
    ]),
    "read_only": ("Read only", "Can look, cannot change anything.", [
        "orders.view", "products.view", "customers.view", "reports.view",
    ]),
    "custom": ("Custom", "Permissions chosen individually.", []),
}


def role_choices():
    return [(key, label) for key, (label, _, _) in ROLES.items()]


def permissions_for_user(user):
    """Everything this user may do. The store owner always has the full set."""
    if not user or not user.is_authenticated or not user.is_staff:
        return set()
    if user.is_superuser:
        return set(ALL_PERMISSIONS)
    profile = getattr(user, "staff_profile", None)
    if profile is None:
        # A staff account created before permissions existed keeps working as a manager
        # rather than silently losing access; the owner can narrow it afterwards.
        return set(ROLES["manager"][2])
    return {code for code in profile.permissions if code in ALL_PERMISSIONS}


def user_can(user, permission):
    return permission in permissions_for_user(user)


class StaffPermission(BasePermission):
    """Checks the permission a view declares for the action being attempted.

    A view sets `permission_map` for per-action permissions and/or
    `required_permission` as the fallback. A view that declares neither is
    refused rather than left open, so a new endpoint cannot be forgotten.
    """

    message = "Your account does not have permission for this."

    def has_permission(self, request, view):
        user = request.user
        if not (user and user.is_authenticated and user.is_staff):
            return False
        needed = getattr(view, "permission_map", {}).get(getattr(view, "action", None))
        if needed is None:
            needed = getattr(view, "required_permission", None)
        if needed is None:
            return False
        return user_can(user, needed)


def require_permission(permission):
    """Same check for the function-based staff endpoints."""
    from functools import wraps
    from rest_framework.exceptions import PermissionDenied

    def decorator(view):
        @wraps(view)
        def wrapper(request, *args, **kwargs):
            if not user_can(request.user, permission):
                raise PermissionDenied("Your account does not have permission for this.")
            return view(request, *args, **kwargs)
        return wrapper
    return decorator
