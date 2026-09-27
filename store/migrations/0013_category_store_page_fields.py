from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("store", "0012_homebanner_content_fields")]
    operations = [
        migrations.AddField(model_name="category", name="headline", field=models.CharField(blank=True, max_length=180)),
        migrations.AddField(model_name="category", name="image_url", field=models.URLField(blank=True)),
        migrations.AddField(model_name="category", name="eyebrow", field=models.CharField(blank=True, max_length=80)),
        migrations.AddField(model_name="category", name="seo_title", field=models.CharField(blank=True, max_length=180)),
        migrations.AddField(model_name="category", name="seo_description", field=models.CharField(blank=True, max_length=320)),
        migrations.AddField(model_name="category", name="show_in_navigation", field=models.BooleanField(default=False)),
    ]
