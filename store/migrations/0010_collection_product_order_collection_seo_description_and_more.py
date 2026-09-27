from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("store", "0009_order_whatsapp_opt_in_order_whatsapp_opt_in_at")]

    operations = [
        migrations.AddField(model_name="collection", name="product_order", field=models.JSONField(blank=True, default=list)),
        migrations.AddField(model_name="collection", name="seo_description", field=models.CharField(blank=True, max_length=320)),
        migrations.AddField(model_name="collection", name="seo_title", field=models.CharField(blank=True, max_length=180)),
    ]
