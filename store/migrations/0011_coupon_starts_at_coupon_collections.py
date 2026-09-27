from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("store", "0010_collection_product_order_collection_seo_description_and_more")]
    operations = [
        migrations.AddField(model_name="coupon", name="starts_at", field=models.DateTimeField(blank=True, null=True)),
        migrations.AddField(model_name="coupon", name="collections", field=models.ManyToManyField(blank=True, to="store.collection")),
    ]
