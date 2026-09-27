from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("store", "0011_coupon_starts_at_coupon_collections")]
    operations = [
        migrations.AddField(model_name="homebanner", name="eyebrow", field=models.CharField(blank=True, max_length=80)),
        migrations.AddField(model_name="homebanner", name="button_label", field=models.CharField(default="Shop now", max_length=40)),
        migrations.AddField(model_name="homebanner", name="placement", field=models.CharField(choices=[("hero", "Hero carousel"), ("promo", "Promotional banner")], default="hero", max_length=12)),
    ]
