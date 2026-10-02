"""Seed the storefront wording that was written during development.

The questions, the shipping policy and the footer text were entered through
the admin on a development machine, so they existed in one SQLite file and
nowhere else. A fresh deployment would have come up with no FAQ section at
all — it renders nothing when there are no questions — a shipping policy page
saying it has not been published yet, and a blank Heygears tile.

Everything here is skipped when a value is already set, so running it against
a store whose owner has since rewritten any of it changes nothing.
"""

from django.db import migrations

FAQS = [
    ("Is 3D Evolution a genuine seller?",
     "Yes. We are a unit of Wyngroups, based in Palayamkottai, Tirunelveli, and every machine, "
     "resin and filament we list comes from the authorised distributor. Stock is held and shipped "
     "by us, so what you order is what leaves our warehouse."),
    ("What warranty and support do you provide?",
     "Manufacturer warranties apply as each maker states them, and we help you raise a claim and "
     "tell you who to contact. Setup, levelling, calibration and print-quality help come from us "
     "directly, by phone or email, for anything you bought here."),
    ("Do you provide a GST bill?",
     "Yes. Tell us your GST number when you order and we will raise the invoice against it."),
    ("Can I cancel my order after it has been placed?",
     "Get in touch as soon as you can. If the parcel has not been handed to the courier we can "
     "usually cancel it and refund you in full. Once it has shipped, it falls under the returns "
     "and refunds policy instead."),
    ("Does my 3D printer need a UPS power supply?",
     "It is worth having. A long print that loses power mid-way is usually a wasted print, and "
     "most machines do not resume cleanly. A small UPS that holds the printer for a few minutes "
     "covers the brief cuts that cause most failures."),
    ("Where can I check the status of my order?",
     "Sign in and open the order under Your orders. It shows the current stage, and the courier "
     "and tracking number once the parcel is on its way."),
]

SHIPPING_POLICY = """We deliver across India from our own warehouse in Tirunelveli.

## What delivery costs
Delivery is charged at checkout and depends on the delivery state. Orders at or above the free-delivery threshold shown at checkout are delivered free. The charge you see before you pay is the charge you pay.

## Dispatch
Orders placed on a working day are usually packed and handed to the courier within two working days. Pre-order items are dispatched when the stock arrives, and we tell you the expected date before you pay.

## Tracking
Once a parcel is with the courier we add the tracking number to your order. Sign in and open the order under Your orders to see it.

## Delivery times
Delivery times are estimates, not guarantees. Once a parcel is with the courier its progress is in their hands, though we will help you chase it.

## On arrival
Please inspect the parcel when it arrives. If it is damaged, tell us straight away with a photograph and keep the packaging until the claim is settled, because the courier may ask to see it.

## Addresses we cannot reach
If the courier cannot deliver to your pincode we will contact you before dispatch and refund you in full if we cannot find another way."""

WORDING = {
    "footer_tagline": "Printers, filament, resin and the tools around them.\nA unit of Wyngroups.",
    "store_address": "11L Saint Thomas Road, Palayamkottai,\nTirunelveli, Tamil Nadu 627002, India",
    "footer_payment_note": "UPI, card and net banking via Razorpay.\nCash on delivery available.",
    "faq_eyebrow": "FREQUENTLY ASKED",
    "faq_heading": "Discover more in our FAQs",
    "faq_intro": "Shoot our team an email and we will get back to you as soon as we can.",
    "faq_button_label": "Contact Us",
    "faq_button_url": "/contact",
    "blog_eyebrow": "BLOG",
    "blog_heading": "From the workshop.",
    "blog_intro": "What we learn running these machines every day — settings, materials and the things nobody tells you.",
    "blog_hero_url": "https://images.pexels.com/photos/19588197/pexels-photo-19588197.jpeg?auto=compress&cs=tinysrgb&w=1600",
    "shipping_policy": SHIPPING_POLICY,
}

# Shipped in the repository but blank: the tile rendered empty because the file
# loads fine, so the storefront's missing-image fallback never fired. With no
# logo the wall sets the maker's name instead, which reads properly.
BLANK_LOGO = "/images/brands/heygears.png"


def seed(apps, schema_editor):
    FaqEntry = apps.get_model("store", "FaqEntry")
    StoreSettings = apps.get_model("store", "StoreSettings")
    Brand = apps.get_model("store", "Brand")

    for order, (question, answer) in enumerate(FAQS):
        FaqEntry.objects.get_or_create(
            question=question, defaults={"answer": answer, "sort_order": order},
        )

    # On a fresh deployment the settings row does not exist yet: the app
    # creates it lazily on first read, which happens after migrate. Without
    # this the shipping policy page would come up saying it has not been
    # published. pk=1 matches StoreSettings.current().
    settings_row = StoreSettings.objects.first() or StoreSettings.objects.create(pk=1)
    if settings_row:
        changed = []
        for field, value in WORDING.items():
            if not getattr(settings_row, field, ""):
                setattr(settings_row, field, value)
                changed.append(field)
        if changed:
            settings_row.save(update_fields=changed)

    Brand.objects.filter(name="Heygears", logo_url=BLANK_LOGO).update(logo_url="")


def unseed(apps, schema_editor):
    """Only the questions are removable: the wording may since have been edited
    and there is no way to tell ours from the owner's."""
    apps.get_model("store", "FaqEntry").objects.filter(
        question__in=[question for question, _ in FAQS],
    ).delete()


class Migration(migrations.Migration):
    dependencies = [("store", "0048_storesettings_blog_eyebrow_and_more")]
    operations = [migrations.RunPython(seed, unseed)]
