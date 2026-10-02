"""Seed the Brand table from the brands the catalogue already carries.

Until now a maker existed in two places and neither was editable: the written
name on every product, and a hardcoded list of logos and tint colours in the
storefront's `brands.ts`. This turns both into rows staff can manage, without
asking anyone to retype a catalogue of 165 products.

The artwork and colours below are lifted verbatim from that file so the brand
wall looks identical the moment this runs. Any maker found on a product but
missing from the list is still created, just without a logo or tint.
"""

from django.db import migrations
from django.utils.text import slugify

# name, logo file, ink, wash — in the order the storefront menu lists them.
KNOWN = [
    ("Bambu Lab", "bambu-lab.png", "#0f9b4a", "#e7f6ec"),
    ("Anycubic", "anycubic.jpg", "#e06100", "#fdf1e5"),
    ("FlashForge", "flashforge.png", "#0a8ea8", "#e5f4f7"),
    ("Snapmaker", "snapmaker.png", "#2f7d5f", "#e8f4ef"),
    ("Elegoo", "elegoo.jpg", "#d42a1e", "#fceceb"),
    ("Creality", "creality.png", "#1856c4", "#e9f0fc"),
    ("Sovol", "sovol.png", "#9a5b18", "#f7efe6"),
    ("Heygears", "heygears.png", "#6a2fb5", "#f0eafb"),
    ("Uniformation", "uniformation.png", "#5c6b7a", "#eef1f4"),
    ("TinkerX", "tinkerx.png", "#c3330f", "#fdeee9"),
    ("JAMG HE Silk", "jamg-he-silk.png", "#c62a7d", "#fbeaf3"),
    ("XTool", "xtool.png", "#3f3d8f", "#ecebf7"),
    ("LaserPecker", "laserpecker.png", "#5f8c12", "#f0f6e6"),
    ("Revopoint", "revopoint.png", "#b07d0a", "#f9f2df"),
]

# Filed under a range but not a maker, so it never belonged on the brand wall.
NOT_A_BRAND = {"Washing & Curing Station"}


def seed(apps, schema_editor):
    Brand = apps.get_model("store", "Brand")
    Product = apps.get_model("store", "Product")

    taken = set()

    def handle(name):
        """A unique slug for a maker, so two similar names cannot collide."""
        base = slugify(name) or "brand"
        candidate, suffix = base, 2
        while candidate in taken:
            candidate, suffix = f"{base}-{suffix}", suffix + 1
        taken.add(candidate)
        return candidate

    for order, (name, logo, ink, wash) in enumerate(KNOWN):
        Brand.objects.get_or_create(
            name=name,
            defaults={
                "slug": handle(name),
                "logo_url": f"/images/brands/{logo}",
                "ink": ink,
                "wash": wash,
                "sort_order": order,
            },
        )

    # Whatever else the catalogue mentions. No logo and no tint: the wall
    # already falls back to a typeset wordmark and the store accent.
    written = {
        value.strip()
        for value in Product.objects.values_list("brand", flat=True).distinct()
        if value and value.strip() and value.strip() not in NOT_A_BRAND
    }
    known = set(dict.fromkeys(name for name, *_ in KNOWN))
    extra = sorted(
        name for name in written
        if name not in known and not any(name.startswith(f"{maker} ") for maker in known)
    )
    for offset, name in enumerate(extra):
        Brand.objects.get_or_create(
            name=name, defaults={"slug": handle(name), "sort_order": len(KNOWN) + offset},
        )

    # Point every product at its maker. The longest matching name wins, so
    # "TinkerX PLA Matte" lands on TinkerX rather than on a shorter neighbour.
    brands = sorted(Brand.objects.all(), key=lambda row: -len(row.name))
    for product in Product.objects.exclude(brand="").only("id", "brand"):
        written_name = (product.brand or "").strip()
        for brand in brands:
            if written_name == brand.name or written_name.startswith(f"{brand.name} "):
                Product.objects.filter(pk=product.pk).update(brand_ref=brand)
                break


def unseed(apps, schema_editor):
    """Unlink first: brand_ref is PROTECT, so the rows cannot go while in use."""
    apps.get_model("store", "Product").objects.update(brand_ref=None)
    apps.get_model("store", "Brand").objects.all().delete()


class Migration(migrations.Migration):
    dependencies = [("store", "0039_brand_product_brand_ref")]
    operations = [migrations.RunPython(seed, unseed)]
