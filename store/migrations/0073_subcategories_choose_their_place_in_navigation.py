"""Give subcategories the same say over the menu that ranges already had.

`show_in_navigation` decided whether a top-level range appeared in the bar, but
the storefront built a range's dropdown from every child record it could find
and never read the flag on them. Subcategories were therefore seeded with the
flag off and shown anyway, which left the admin's "Show in navigation" tick
doing nothing at all on a child and the owner with no way to take one down.

The storefront now honours the flag at every level. Without this migration that
change alone would empty every dropdown in the shop, because no child has ever
had the flag set, so the children standing in the menu today are turned on here
and the menus come through the change looking as they did.

Spare Parts is the exception the owner asked for: its Bambu Lab child exists so
the old /shop?category=Spare%20Parts&brand=Bambu%20Lab link keeps resolving,
not to be browsed to, so it stays off and Spare Parts loses its dropdown while
keeping that link alive.

Reversing restores the previous state, where no subcategory carried the flag.
"""
from django.db import migrations

# The one range whose children stay out of the menu. Matched case-insensitively
# on the name, because a renamed range should simply stop matching and keep its
# dropdown rather than silently lose it.
WITHOUT_DROPDOWN = ["spare parts"]


def show_existing_subcategories(apps, schema_editor):
    Category = apps.get_model("store", "Category")
    hidden = {
        category.id
        for category in Category.objects.filter(parent__isnull=True)
        if category.name.strip().lower() in WITHOUT_DROPDOWN
    }
    # Only the children standing in the menu today. A deeper level is reached
    # through its own parent, so walking one generation at a time keeps a
    # grandchild of Spare Parts out too.
    by_parent = {}
    for child in Category.objects.filter(parent__isnull=False):
        by_parent.setdefault(child.parent_id, []).append(child)

    def walk(parent_id, allowed):
        for child in by_parent.get(parent_id, []):
            if allowed:
                Category.objects.filter(pk=child.pk).update(show_in_navigation=True)
            walk(child.pk, allowed)

    for root in Category.objects.filter(parent__isnull=True):
        walk(root.pk, root.pk not in hidden)


def hide_every_subcategory(apps, schema_editor):
    Category = apps.get_model("store", "Category")
    Category.objects.filter(parent__isnull=False).update(show_in_navigation=False)


class Migration(migrations.Migration):

    dependencies = [("store", "0072_product_is_reserve")]

    operations = [
        migrations.RunPython(show_existing_subcategories, hide_every_subcategory),
    ]
