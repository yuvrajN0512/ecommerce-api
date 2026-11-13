"""Shipping zones, and the pincode table grown out of DeliveryZone.

`DeliveryZone` held a pincode, a fee, a note and an active flag, and nothing
ever read it -- no serializer, no view, no url. It is the shape the pincode
serviceability table needs, so it is renamed and extended rather than dropped
and rebuilt beside it. A rename carries any rows with it; a drop would not, and
this repository cannot know what a deployed database has in that table.

`shipping_fee_paise` becomes `shipping_fee_override_paise` and turns nullable.
Zero was the old "no fee" and is now a real answer meaning this pincode ships
free, so null has to carry "leave the zone's rate alone" instead. Any existing
row therefore reads as a deliberate zero rather than silently overriding to
free -- which is what it meant when the column was not nullable.

One default ShippingProfile is created, because a zone has to belong to one and
a shop with no profile at all could not have zones. Nothing is assigned to it
here: assignment arrives with the editor that manages it, and until then the
default profile is simply where every product lives.
"""

import django.core.validators
import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models


def create_default_profile(apps, schema_editor):
    ShippingProfile = apps.get_model("store", "ShippingProfile")
    if not ShippingProfile.objects.filter(is_default=True).exists():
        ShippingProfile.objects.create(
            name="General shipping",
            description="Every product that no other profile claims.",
            is_default=True,
            is_active=True,
        )


def drop_default_profile(apps, schema_editor):
    """Only the untouched default goes, so a profile in use is never deleted."""
    ShippingProfile = apps.get_model("store", "ShippingProfile")
    ShippingProfile.objects.filter(is_default=True, zones__isnull=True).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("store", "0073_subcategories_choose_their_place_in_navigation"),
    ]

    operations = [
        # ---- the table that already exists, carried over with its rows ----
        migrations.RenameModel(old_name="DeliveryZone", new_name="PincodeServiceability"),
        migrations.RenameField(
            model_name="pincodeserviceability",
            old_name="shipping_fee_paise",
            new_name="shipping_fee_override_paise",
        ),
        migrations.AlterField(
            model_name="pincodeserviceability",
            name="shipping_fee_override_paise",
            field=models.PositiveIntegerField(blank=True, default=None, null=True),
        ),
        migrations.AlterField(
            model_name="pincodeserviceability",
            name="pincode",
            field=models.CharField(
                max_length=6, unique=True,
                validators=[django.core.validators.RegexValidator("^[0-9]{6}$", "Enter exactly six digits.")],
            ),
        ),
        migrations.AddField(
            model_name="pincodeserviceability", name="city",
            field=models.CharField(blank=True, max_length=100),
        ),
        migrations.AddField(
            model_name="pincodeserviceability", name="state",
            field=models.CharField(blank=True, max_length=100),
        ),
        migrations.AddField(
            model_name="pincodeserviceability", name="country",
            field=models.CharField(default="IN", max_length=2),
        ),
        migrations.AddField(
            model_name="pincodeserviceability", name="delivery_available",
            field=models.BooleanField(default=True),
        ),
        migrations.AddField(
            model_name="pincodeserviceability", name="estimated_days",
            field=models.PositiveSmallIntegerField(blank=True, default=None, null=True),
        ),
        # Existing rows have no timestamps; they are stamped at migration time,
        # which is the earliest moment this table can honestly claim to know.
        migrations.AddField(
            model_name="pincodeserviceability", name="created_at",
            field=models.DateTimeField(auto_now_add=True, default=django.utils.timezone.now),
            preserve_default=False,
        ),
        migrations.AddField(
            model_name="pincodeserviceability", name="updated_at",
            field=models.DateTimeField(auto_now=True),
        ),
        migrations.AlterModelOptions(
            name="pincodeserviceability",
            options={"ordering": ["pincode"], "verbose_name_plural": "pincode serviceability"},
        ),

        # ---- the new tables ----
        migrations.CreateModel(
            name="ShippingProfile",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=80)),
                ("description", models.CharField(blank=True, max_length=240)),
                ("is_default", models.BooleanField(default=False)),
                ("is_active", models.BooleanField(default=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={"ordering": ["-is_default", "name", "id"]},
        ),
        migrations.CreateModel(
            name="ShippingZone",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=80)),
                ("country", models.CharField(default="IN", max_length=2)),
                ("states", models.JSONField(blank=True, default=list)),
                ("cities", models.JSONField(blank=True, default=list)),
                ("pincodes", models.JSONField(blank=True, default=list)),
                ("is_active", models.BooleanField(default=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={"ordering": ["profile_id", "name", "id"]},
        ),
        migrations.AddConstraint(
            model_name="shippingprofile",
            constraint=models.UniqueConstraint(
                condition=models.Q(("is_default", True)), fields=("is_default",),
                name="one_default_shipping_profile",
            ),
        ),
        migrations.AddField(
            model_name="shippingzone", name="profile",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE, related_name="zones",
                to="store.shippingprofile",
            ),
        ),
        migrations.AddField(
            model_name="pincodeserviceability", name="zone",
            field=models.ForeignKey(
                blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                related_name="pincodes_served", to="store.shippingzone",
            ),
        ),
        migrations.AddConstraint(
            model_name="shippingzone",
            constraint=models.UniqueConstraint(fields=("profile", "name"), name="zone_name_unique_per_profile"),
        ),
        migrations.RunPython(create_default_profile, drop_default_profile),
    ]
