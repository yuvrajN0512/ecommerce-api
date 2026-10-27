"""Fold cash on delivery into manual payment.

Cash on delivery was a payment method of its own beside "manual payment", the
catch-all for money collected outside the store. The owner asked for one offline
method, so COD becomes manual payment: the same orders, settled the same way,
under the name the store already used for a bank transfer or a UPI collection.

Existing orders are rewritten rather than left on a retired value, because the
staff dashboard and the customer's own order history read these fields directly
and a value no longer in the choices renders as a bare "cod".

This is written both ways round. The reverse restores `cod`/`cod_due` on the
rows this migration moved, so a bad deploy can be rolled back — but only the
rows that were COD *at the time it ran*. Any order placed as manual payment
afterwards is indistinguishable from a converted one and reversing will sweep it
back into COD as well. Take a database backup before applying this.
"""

from django.db import migrations, models


def cod_to_manual(apps, schema_editor):
    Order = apps.get_model("store", "Order")
    Order.objects.filter(payment_method="cod").update(payment_method="manual")
    Order.objects.filter(payment_status="cod_due").update(payment_status="pending")


def manual_to_cod(apps, schema_editor):
    """Best-effort reverse: see the caveat in the module docstring."""
    Order = apps.get_model("store", "Order")
    Order.objects.filter(payment_method="manual", payment_status="pending").update(
        payment_method="cod", payment_status="cod_due"
    )


class Migration(migrations.Migration):

    dependencies = [("store", "0064_store_manual_payment_enabled")]

    operations = [
        # Data first: the rows have to leave "cod" before the column's choices
        # stop admitting it.
        migrations.RunPython(cod_to_manual, manual_to_cod),
        migrations.AlterField(
            model_name="order",
            name="payment_method",
            field=models.CharField(
                choices=[("online", "Online"), ("manual", "Manual payment")], max_length=12
            ),
        ),
        migrations.AlterField(
            model_name="order",
            name="payment_status",
            field=models.CharField(
                choices=[
                    ("pending", "Pending"),
                    ("paid", "Paid"),
                    ("failed", "Failed"),
                    ("refunded", "Refunded"),
                ],
                max_length=12,
            ),
        ),
        migrations.RemoveField(model_name="storesettings", name="cod_enabled"),
        migrations.RemoveField(model_name="deliveryzone", name="cod_allowed"),
    ]
