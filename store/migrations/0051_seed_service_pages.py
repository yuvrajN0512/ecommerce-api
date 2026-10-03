"""The four service and support pages, moved out of the frontend.

Until now these lived in a `PAGES` constant in ServicePage.tsx and the menu that
reached them lived in catalogue.ts. The storefront now reads them from the API,
so without this migration the four addresses in the navigation would go to a
"page does not exist" the moment it deploys.

The copy is carried across word for word, including the photographs: the
pictures were Pexels ids passed through a helper, and the same two widths that
helper was called with (1600 for a hero, 900 for a block) are baked into the
URLs here. The owner can replace any of it from the admin afterwards, which is
the point of the move.

Written with `get_or_create` on the address, so running it against a database
where the owner has already written one of these pages leaves their version
alone rather than overwriting it.
"""

from django.db import migrations


def photo(pexels_id, width):
    return (f"https://images.pexels.com/photos/{pexels_id}/pexels-photo-{pexels_id}.jpeg"
            f"?auto=compress&cs=tinysrgb&w={width}")


PAGES = [
    {
        "menu": "services",
        "slug": "3d-printing",
        "nav_label": "3D Print",
        "sort_order": 0,
        "eyebrow": "SERVICES",
        "title": "3D printing service",
        "intro": "Send us your model and we will print it on the machines we sell and support.",
        "hero_image_url": photo(15686999, 1600),
        "hero_alt": "An enclosed FDM printer part-way through a print, lit from inside",
        "hero_kicker": "Printed in our own workshop, on the machines we stock",
        "points": [
            "Tell us the material, finish and quantity you need.",
            "FDM and resin, printed on the printers in our own workshop.",
            "We come back with a quote and a lead time before anything is printed.",
        ],
        "blocks": [
            {
                "heading": "Resin, for detail you can read",
                "body": "Miniatures, dental and jewellery models, and any part where the layer lines would show. MSLA printing holds fine text and thin walls that an FDM machine would round over.",
                "points": ["Down to 0.01 mm layers", "Washed and cured before it reaches you", "Standard, tough, water-washable and casting resins"],
                "image": photo(12268465, 900),
                "alt": "A resin printer lifting a finished print clear of the vat",
            },
            {
                "heading": "Finished, checked and handed over",
                "body": "Supports removed, the part checked against your drawing, and the first layer of finishing done. Tell us if you want it sanded, primed or painted and we will quote that with the print.",
                "points": ["Supports and brims removed", "Measured against the dimensions you gave", "Sanding, priming and painting on request"],
                "image": photo(17509941, 900),
                "alt": "Freshly printed orange parts being lifted from a build plate",
            },
        ],
        "notes_heading": "What we need from you",
        "notes": [
            {"heading": "A model", "body": "STL, OBJ, 3MF or STEP. No model yet? Our design service can build one."},
            {"heading": "The size", "body": "Tell us the finished dimensions, or say “as modelled” and we print it to scale."},
            {"heading": "Where it is used", "body": "Indoors, outdoors, under load or on show. It decides the material."},
            {"heading": "How many", "body": "One-offs are welcome. Short runs get a better price per part."},
        ],
    },
    {
        "menu": "services",
        "slug": "design",
        "nav_label": "Design",
        "sort_order": 1,
        "eyebrow": "SERVICES",
        "title": "Design service",
        "intro": "Have an idea but no model? We can prepare a printable file for you.",
        "hero_image_url": photo(19149826, 1600),
        "hero_alt": "A laptop showing a part in CAD beside the printer building it",
        "hero_kicker": "From a sketch on paper to a part in your hand",
        "points": [
            "Work from a sketch, drawing, photograph or an existing part.",
            "You get a print-ready file, and we can print it for you too.",
            "Tell us the size, tolerance and the material you have in mind.",
        ],
        "blocks": [
            {
                "heading": "Start from whatever you have",
                "body": "A sketch on paper, a photograph with a ruler beside it, a drawing from a supplier, or the broken part itself. We work from what you can give us rather than asking you to produce a drawing first.",
                "points": ["Hand sketches and dimensioned drawings", "Photographs of the part in place", "The original part, measured here"],
                "image": photo(15584332, 900),
                "alt": "The toolhead of a Bambu Lab printer in close-up, the kind of part we are asked to copy",
            },
            {
                "heading": "Modelled in 3D, then checked for print",
                "body": "Built in 3D and modelled parametrically, so a dimension can change later without the model being rebuilt. Clearances, wall thickness and tolerances are set for the material it will be printed in, because a part that fits in PLA can bind in ABS.",
                "points": ["Parametric, so changes stay cheap", "Clearances set for the chosen material", "Overhangs and supports checked before it goes on the bed"],
                "image": photo(28655002, 900),
                "alt": "A three-dimensional model being built in modelling software on a laptop",
            },
            {
                "heading": "Custom and one-off designs",
                "body": "Customised design is available on its own, not only as a step before printing. Shop fittings, workshop organisers, enclosures for your own electronics, replacement parts no longer sold, awards and gifts carrying your own name or logo.",
                "points": ["Bespoke parts designed around your measurements", "Your logo, name or branding worked into the part", "Obsolete and discontinued parts recreated"],
                "image": photo(17301204, 900),
                "alt": "A drawer filled with custom printed organiser bins holding components",
            },
        ],
        "notes_heading": "How a design job runs",
        "notes": [
            {"heading": "1. Brief", "body": "Send what you have. We come back with questions and a fixed price."},
            {"heading": "2. First model", "body": "You see a render and the dimensions before anything is printed."},
            {"heading": "3. Revisions", "body": "Two rounds of changes are included in the quoted price."},
            {"heading": "4. Files", "body": "You keep the print-ready file and the editable source."},
        ],
    },
    {
        "menu": "support",
        "slug": "technical",
        "nav_label": "Tech Support",
        "sort_order": 0,
        "eyebrow": "SUPPORT",
        "title": "Technical support",
        "intro": "Help with a printer, scanner or engraver you bought from us.",
        "hero_image_url": photo(12656436, 1600),
        "hero_alt": "The extruder and wiring of a 3D printer in close-up",
        "hero_kicker": "Talk to someone who runs these machines daily",
        "points": [
            "Setup, levelling, calibration and firmware.",
            "Print quality problems, and which settings to change.",
            "Warranty and spare parts for the brands we stock.",
        ],
        "blocks": [
            {
                "heading": "Setup, levelling and calibration",
                "body": "Unboxing through to a first successful print. We walk you through bed levelling, Z-offset, e-steps and flow, and we will stay on the call while you run the test print rather than leaving you with a checklist.",
                "points": ["First setup and assembly checks", "Bed levelling and Z-offset", "Flow, e-steps and temperature towers"],
                "image": photo(12698670, 900),
                "alt": "A printer hotend positioned just above the build plate",
            },
            {
                "heading": "When prints go wrong",
                "body": "Stringing, warping, layer shifts, under-extrusion, a first layer that will not stick. Send a photograph of the failed print and the profile you used, and we will tell you which setting to change and why.",
                "points": ["Send a photo and your slicer profile", "Adhesion, stringing, warping and layer shifts", "Profiles tuned for the filament you bought"],
                "image": photo(13513543, 900),
                "alt": "A printer hotend assembly lit against a dark workshop",
            },
        ],
        "notes_heading": "Warranty and spare parts",
        "notes": [
            {"heading": "In warranty", "body": "Bought from us and still in warranty? We handle the claim with the maker for you."},
            {"heading": "Spares", "body": "Nozzles, hotends, belts, build plates and boards for the brands we stock."},
            {"heading": "Out of warranty", "body": "We will still diagnose it and quote the part, whatever its age."},
            {"heading": "In the workshop", "body": "Bring the machine to Palayamkottai if it is easier than shipping it."},
        ],
    },
    {
        "menu": "support",
        "slug": "sales",
        "nav_label": "Sales Support",
        "sort_order": 1,
        "eyebrow": "SUPPORT",
        "title": "Sales support",
        "intro": "Questions before you buy, answered by someone who uses these machines.",
        "hero_image_url": photo(19124400, 1600),
        "hero_alt": "A tablet on a workbench beside a running 3D printer",
        "hero_kicker": "Advice from people who print every day, not a script",
        "points": [
            "Which printer or material suits the work you are doing.",
            "Stock, delivery times and order status.",
            "Bulk and institutional pricing for schools, labs and studios.",
        ],
        "blocks": [
            {
                "heading": "Which machine suits the work",
                "body": "Tell us what you want to make and how often, and we will point at a machine rather than a price bracket. Sometimes that is a cheaper printer than you were looking at, and we will say so.",
                "points": ["Matched to the parts you actually print", "Running costs, not just the sticker price", "What it needs around it: space, power, ventilation"],
                "image": photo(17509939, 900),
                "alt": "A printed model resting on the bed of a printer in a busy workshop",
            },
            {
                "heading": "Schools, labs and studios",
                "body": "Bulk and institutional pricing, quotations against a purchase order, and help writing the specification if your procurement needs one. We can set the machines up on site and train the people who will run them.",
                "points": ["Quotations against a purchase order", "Classroom and lab sets priced together", "On-site setup and training"],
                "image": photo(18296450, 900),
                "alt": "A 3D printer running in a workshop stocked with filament",
            },
        ],
        "notes_heading": "Before you order",
        "notes": [
            {"heading": "Stock", "body": "Ask and we will confirm what is on the shelf before you pay."},
            {"heading": "Delivery", "body": "Dispatched from our own warehouse with tracking on every order."},
            {"heading": "Order status", "body": "Track it yourself at any time, or message us and we will look."},
            {"heading": "Payment", "body": "UPI, card and net banking through Razorpay, or cash on delivery."},
        ],
    },
]


def seed(apps, schema_editor):
    ServicePage = apps.get_model("store", "ServicePage")
    for page in PAGES:
        ServicePage.objects.get_or_create(
            menu=page["menu"],
            slug=page["slug"],
            defaults={**{key: value for key, value in page.items() if key not in {"menu", "slug"}},
                      "status": "published"},
        )


def unseed(apps, schema_editor):
    """Remove only the four addresses this migration introduced.

    Anything the owner has written since keeps its own slug and is left alone.
    """
    ServicePage = apps.get_model("store", "ServicePage")
    for page in PAGES:
        ServicePage.objects.filter(menu=page["menu"], slug=page["slug"]).delete()


class Migration(migrations.Migration):

    dependencies = [("store", "0050_servicepage")]

    operations = [migrations.RunPython(seed, unseed)]
