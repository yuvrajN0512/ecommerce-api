"""The About us page, moved out of the frontend.

It was two paragraphs and a hero in a component in App.tsx, reachable only from
a footer column that has since been removed. Carried across word for word here
so it becomes a page the owner can edit, and so the link the nav points at
resolves to something.

The hero is the same Pexels photograph the component used, at the width the
PageHero helper asked for.

`get_or_create` on the address, so running this where an About page already
exists leaves that one alone.
"""

from django.db import migrations

HERO = ("https://images.pexels.com/photos/17716911/pexels-photo-17716911.jpeg"
        "?auto=compress&cs=tinysrgb&w=1600")

PAGE = {
    "menu": "about",
    "slug": "about-us",
    "nav_label": "About us",
    "sort_order": 0,
    "eyebrow": "ABOUT US",
    "title": "About 3D Evolution",
    "intro": "We supply 3D printers, resin, filament and the tools around them to hobbyists, "
             "makers and professionals across India.",
    "hero_image_url": HERO,
    "hero_alt": "An enclosed 3D printer running in a workshop, lit from inside",
    "hero_kicker": "Printers, filament, resin and the tools around them — stocked and shipped by us.",
    "points": [
        "Everything we list is stocked and shipped by us.",
        "What you order is what leaves our warehouse.",
        "3D Evolution is a unit of Wyngroups.",
    ],
    "blocks": [],
    "notes_heading": "",
    "notes": [],
    "contact_heading": "Talk to us",
    "contact_body": "Questions about an order, a machine or anything we stock — we are happy to help.",
    "status": "published",
}


def seed(apps, schema_editor):
    ServicePage = apps.get_model("store", "ServicePage")
    ServicePage.objects.get_or_create(
        menu=PAGE["menu"], slug=PAGE["slug"],
        defaults={key: value for key, value in PAGE.items() if key not in {"menu", "slug"}},
    )


def unseed(apps, schema_editor):
    ServicePage = apps.get_model("store", "ServicePage")
    ServicePage.objects.filter(menu=PAGE["menu"], slug=PAGE["slug"]).delete()


class Migration(migrations.Migration):

    dependencies = [("store", "0059_alter_servicepage_menu")]

    operations = [migrations.RunPython(seed, unseed)]
