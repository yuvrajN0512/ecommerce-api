"""Carry the hardcoded "Talk to us" wording onto the pages that showed it.

The block used to be written into ServicePage.tsx, so every service and support
page closed with the same two lines. They are editable per page now, and this
puts the existing wording in the field rather than leaving four pages suddenly
closing on nothing.

Only rows that have not been given their own wording are touched, so running
this against a database where the owner has already edited a page leaves their
words alone.
"""

from django.db import migrations

HEADING = "Talk to us"
BODY = "Send the details and we will reply with what it costs and how long it takes."


def seed(apps, schema_editor):
    ServicePage = apps.get_model("store", "ServicePage")
    ServicePage.objects.filter(contact_heading="").update(contact_heading=HEADING)
    ServicePage.objects.filter(contact_body="").update(contact_body=BODY)


def unseed(apps, schema_editor):
    ServicePage = apps.get_model("store", "ServicePage")
    ServicePage.objects.filter(contact_heading=HEADING).update(contact_heading="")
    ServicePage.objects.filter(contact_body=BODY).update(contact_body="")


class Migration(migrations.Migration):

    dependencies = [("store", "0054_servicepage_contact_body_servicepage_contact_heading")]

    operations = [migrations.RunPython(seed, unseed)]
