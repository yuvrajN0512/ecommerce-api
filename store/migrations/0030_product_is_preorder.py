from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("store", "0029_variant_gallery_urls")]

    operations = [
        migrations.AddField(
            model_name="product",
            name="is_preorder",
            field=models.BooleanField(default=False),
        ),
    ]
