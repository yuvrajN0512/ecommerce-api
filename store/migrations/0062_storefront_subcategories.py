from django.db import migrations, models
from django.db.models import Count
from django.utils.text import slugify


def seed_existing_subcategories(apps, schema_editor):
    """Turn the live brand/material submenu into editable category children.

    Products stay assigned to their parent category because that assignment also
    controls shipping rates. The child keeps the written brand used by its link.
    """
    Category = apps.get_model("store", "Category")
    Product = apps.get_model("store", "Product")
    parents = {row.id: row for row in Category.objects.filter(parent__isnull=True)}
    taken = set(Category.objects.values_list("slug", flat=True))
    existing = {(row.parent_id, row.name.casefold()) for row in Category.objects.exclude(parent__isnull=True)}
    counts = {}
    groups = (Product.objects.filter(category_ref_id__in=parents, status="active")
              .exclude(brand="")
              .values("category_ref_id", "brand")
              .annotate(total=Count("id"))
              .order_by("category_ref_id", "-total", "brand"))
    for group in groups:
        parent_id, brand = group["category_ref_id"], group["brand"].strip()
        if not brand or (parent_id, brand.casefold()) in existing:
            continue
        parent = parents[parent_id]
        base = slugify(f"{parent.slug}-{brand}")[:45].strip("-") or "subcategory"
        handle, suffix = base, 2
        while handle in taken:
            ending = f"-{suffix}"
            handle = f"{base[:50-len(ending)].rstrip('-')}{ending}"
            suffix += 1
        Category.objects.create(
            name=brand[:100], slug=handle, parent_id=parent_id,
            brand_filter=brand[:100], is_active=True,
            show_in_navigation=False, sort_order=counts.get(parent_id, 0),
        )
        taken.add(handle)
        existing.add((parent_id, brand.casefold()))
        counts[parent_id] = counts.get(parent_id, 0) + 1


class Migration(migrations.Migration):
    dependencies = [("store", "0061_product_list_index")]
    operations = [
        migrations.AddField(
            model_name="category",
            name="brand_filter",
            field=models.CharField(blank=True, default="", max_length=100),
        ),
        migrations.RunPython(seed_existing_subcategories, migrations.RunPython.noop),
    ]
