"""Retire the old delivery pricing and put zone rates in its place.

The shop priced delivery from three numbers on StoreSettings (a flat rate, a
home-state rate and a free-shipping threshold), optional per-category rates on
Category, and a table of weight bands. The owner asked for that to go and to
start again on zones, so these columns and `ShippingWeightRate` are dropped
rather than carried across; `store.shipping` prices every cart now.

**This deletes delivery pricing.** The rates in those columns and bands are
gone with them, on purpose and at the owner's instruction. Reversing restores
the columns, not the figures that were in them -- a reverse brings back a shop
charging nothing for delivery until the numbers are typed again.

Until zones and rates are configured, no rate covers any cart and checkout
refuses to take orders rather than shipping them free. That is the intended
state of a shop that has not set its prices yet.

`home_state` stays. It is a plain fact about where the shop is, still shown in
settings, and no longer prices anything by itself.
"""

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('store', '0074_shipping_zones_and_pincode_serviceability'),
    ]

    operations = [
        migrations.RemoveField(
            model_name='category',
            name='home_state_shipping_fee_paise',
        ),
        migrations.RemoveField(
            model_name='category',
            name='standard_shipping_fee_paise',
        ),
        migrations.RemoveField(
            model_name='storesettings',
            name='free_shipping_threshold_paise',
        ),
        migrations.RemoveField(
            model_name='storesettings',
            name='home_state_shipping_fee_paise',
        ),
        migrations.RemoveField(
            model_name='storesettings',
            name='standard_shipping_fee_paise',
        ),
        migrations.CreateModel(
            name='ShippingRate',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('name', models.CharField(max_length=80)),
                ('description', models.CharField(blank=True, max_length=240)),
                ('kind', models.CharField(choices=[('flat', 'Flat rate'), ('free', 'Free shipping'), ('weight', 'By weight'), ('order_value', 'By order value'), ('carrier', 'Carrier calculated')], default='flat', max_length=16)),
                ('amount_paise', models.PositiveIntegerField(default=0)),
                ('min_order_paise', models.PositiveIntegerField(default=0)),
                ('max_order_paise', models.PositiveIntegerField(blank=True, default=None, null=True)),
                ('min_grams', models.PositiveIntegerField(default=0)),
                ('max_grams', models.PositiveIntegerField(blank=True, default=None, null=True)),
                ('free_over_paise', models.PositiveIntegerField(blank=True, default=None, null=True)),
                ('min_delivery_days', models.PositiveSmallIntegerField(blank=True, default=None, null=True)),
                ('max_delivery_days', models.PositiveSmallIntegerField(blank=True, default=None, null=True)),
                ('is_active', models.BooleanField(default=True)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('category', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, related_name='shipping_rates', to='store.category')),
                ('zone', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='rates', to='store.shippingzone')),
            ],
            options={
                'ordering': ['zone_id', 'amount_paise', 'id'],
            },
        ),
        migrations.DeleteModel(
            name='ShippingWeightRate',
        ),
        migrations.AddConstraint(
            model_name='shippingrate',
            constraint=models.CheckConstraint(condition=models.Q(('max_order_paise__isnull', True), ('max_order_paise__gt', models.F('min_order_paise')), _connector='OR'), name='shipping_rate_order_window_not_inverted'),
        ),
        migrations.AddConstraint(
            model_name='shippingrate',
            constraint=models.CheckConstraint(condition=models.Q(('max_grams__isnull', True), ('max_grams__gt', models.F('min_grams')), _connector='OR'), name='shipping_rate_weight_window_not_inverted'),
        ),
    ]
