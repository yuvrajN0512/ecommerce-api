"""Three catalogue changes asked for by the owner.

1. Resin Printer gains a "Washing and Curing" range, for the wash/cure stations
   that are sold alongside a resin printer rather than being a brand of one.
2. Resin gains Anycubic, Elegoo and Special Resin.
3. Filament's TinkerX entries become one "TinkerX" brand holding its materials.
   The menu asked for is Filament -> TinkerX -> PLA, so the five "TinkerX <x>"
   children move a level down and drop the brand from their own names.

Only the brand_filter strings decide which products a menu entry lists, and they
are left exactly as they were, so every entry keeps showing what it showed
before -- the tree above them is what changes. Each step checks for what it is
about to create, so running this against a catalogue that already has these
ranges does nothing.
"""

from django.db import migrations

# Children to add, as (parent slug, name, slug, brand_filter). An empty
# brand_filter means the range is filled by assigning products to it rather than
# by matching a brand name, which is what "Washing and Curing" and "Special
# Resin" need -- neither is a maker.
NEW_CHILDREN = [
    ("resin-printer", "Washing and Curing", "resin-printer-washing-and-curing", ""),
    ("resin", "Anycubic", "resin-anycubic", "Anycubic"),
    ("resin", "Elegoo", "resin-elegoo", "Elegoo"),
    ("resin", "Special Resin", "resin-special-resin", ""),
]

# The TinkerX materials, as (existing slug, name once it sits under TinkerX).
TINKERX_MATERIALS = [
    ("filament-tinkerx-pla", "PLA"),
    ("filament-tinkerx-pla-matte", "PLA Matte"),
    ("filament-tinkerx-petg", "PETG"),
    ("filament-tinkerx-tpu", "TPU"),
    ("filament-tinkerx-abs", "ABS"),
]

TINKERX_SLUG = "filament-tinkerx"


def apply(apps, schema_editor):
    Category = apps.get_model("store", "Category")

    for parent_slug, name, slug, brand_filter in NEW_CHILDREN:
        parent = Category.objects.filter(slug=parent_slug).first()
        if parent is None or Category.objects.filter(slug=slug).exists():
            continue
        Category.objects.create(
            name=name, slug=slug, parent=parent, brand_filter=brand_filter,
            is_active=True, show_in_navigation=False,
            sort_order=Category.objects.filter(parent=parent).count(),
        )

    filament = Category.objects.filter(slug="filament").first()
    if filament is None:
        return
    tinkerx = Category.objects.filter(slug=TINKERX_SLUG).first()
    if tinkerx is None:
        tinkerx = Category.objects.create(
            # "TinkerX" matches every "TinkerX <material>" product, because the
            # shop's brand filter claims the family. So this entry lists the
            # whole range and each child below it narrows to one material.
            name="TinkerX", slug=TINKERX_SLUG, parent=filament, brand_filter="TinkerX",
            is_active=True, show_in_navigation=False, sort_order=0,
        )
    for order, (slug, name) in enumerate(TINKERX_MATERIALS):
        Category.objects.filter(slug=slug, parent=filament).update(
            parent=tinkerx, name=name, sort_order=order,
        )


def undo(apps, schema_editor):
    Category = apps.get_model("store", "Category")

    filament = Category.objects.filter(slug="filament").first()
    tinkerx = Category.objects.filter(slug=TINKERX_SLUG).first()
    if filament is not None and tinkerx is not None:
        for order, (slug, name) in enumerate(TINKERX_MATERIALS):
            Category.objects.filter(slug=slug, parent=tinkerx).update(
                parent=filament, name=f"TinkerX {name}", sort_order=order,
            )
        # Safe now that nothing is parented to it. A child added by hand after
        # the fact would make this raise rather than orphan someone's work.
        tinkerx.delete()

    for _, _, slug, _ in NEW_CHILDREN:
        # Same rule: only remove a range nobody has filled or nested under.
        row = Category.objects.filter(slug=slug).first()
        if row is not None and not row.children.exists() and not row.products.exists():
            row.delete()


class Migration(migrations.Migration):

    dependencies = [("store", "0069_widen_variant_swatch")]

    operations = [migrations.RunPython(apply, undo)]
