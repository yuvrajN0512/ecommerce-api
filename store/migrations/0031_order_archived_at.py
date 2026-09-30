from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("store", "0030_product_is_preorder")]

    operations = [
        migrations.AddField(
            model_name="order",
            name="archived_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
