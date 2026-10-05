"""Remove the unused iCarry field while retaining any historic reference."""

from django.db import migrations


def preserve_legacy_shipment_ids(apps, schema_editor):
    Order = apps.get_model("store", "Order")
    for order in Order.objects.exclude(icarry_shipment_id="").iterator():
        note = f"Legacy iCarry shipment ID: {order.icarry_shipment_id}"
        if note not in order.staff_note:
            order.staff_note = f"{order.staff_note}\n{note}".strip()
            order.save(update_fields=["staff_note"])


class Migration(migrations.Migration):
    dependencies = [("store", "0062_storefront_subcategories")]

    operations = [
        migrations.RunPython(preserve_legacy_shipment_ids, migrations.RunPython.noop),
        migrations.RemoveField(model_name="order", name="icarry_shipment_id"),
    ]
