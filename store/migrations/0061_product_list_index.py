from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('store', '0060_seed_about_page'),
    ]

    operations = [
        migrations.AddIndex(
            model_name='product',
            index=models.Index(fields=['status', '-created_at', 'id'], name='store_product_list_idx'),
        ),
    ]
