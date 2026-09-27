"""Import the 3D Evolution catalogue exactly as the shop publishes it.

The store's own Shopify collections are the menu, so they decide both which
products exist and which range each one sits in. Nothing is inferred and nothing
is invented: a product is imported only if the shop lists it in a menu collection.
"""

import json
import re
import urllib.request
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from store.models import Category, Collection, Product, StockMovement, Variant

SHOP = "https://3devolution.in"

# The menu, in the order the shop shows it: (collection handle, label, [sub-collections]).
# A sub-collection is a brand or material and becomes the product's brand.
MENU = [
    ("3d-printer", "3D Printer", ["bambulab", "anycubic", "flashforge", "snapmaker", "elegoo-3d-printer", "creality", "sovol"]),
    ("resin-printer", "Resin Printer", ["elegoo-resin-printer", "anycubic-resin-printer", "heygears-resin-printer", "uniformation", "creality-resin", "washing-curing-station"]),
    ("filament", "Filament", ["tinkerx-pla", "tinkerx-matte", "tinkerx-petg", "tinkerx-abs", "tinkerx-tpu", "tinkerx", "elegoo-filament", "jamg-he-silk"]),
    ("resin", "Resin", ["anycubic-resin", "elegoo-resin"]),
    ("laser-engraver", "Laser Engraver", ["xtool"]),
    ("3d-scanner-1", "3D Scanner", ["revopoint"]),
    ("spare-parts", "Spare Parts", []),
    ("3d-pen", "3D Pen", []),
    ("maker-supply", "Maker supply", []),
]

# Sub-collection handle -> the brand or material the shop calls it.
SUB_LABELS = {
    "bambulab": "Bambu Lab", "anycubic": "Anycubic", "flashforge": "FlashForge", "snapmaker": "Snapmaker",
    "elegoo-3d-printer": "Elegoo", "creality": "Creality", "sovol": "Sovol",
    "elegoo-resin-printer": "Elegoo", "anycubic-resin-printer": "Anycubic", "heygears-resin-printer": "Heygears",
    "uniformation": "Uniformation", "creality-resin": "Creality", "washing-curing-station": "Washing & Curing Station",
    "tinkerx": "TinkerX", "tinkerx-pla": "TinkerX PLA", "tinkerx-matte": "TinkerX PLA Matte",
    "tinkerx-petg": "TinkerX PETG", "tinkerx-abs": "TinkerX ABS", "tinkerx-tpu": "TinkerX TPU",
    "elegoo-filament": "Elegoo", "jamg-he-silk": "JAMG HE Silk",
    "anycubic-resin": "Anycubic", "elegoo-resin": "Elegoo",
    "xtool": "xTool", "revopoint": "Revopoint",
}

# A PositiveIntegerField holds about Rs 2.1 crore in paise.
MAX_PRICE_PAISE = 2_000_000_000


def clean(html):
    text = re.sub(r"<[^>]+>", " ", html or "")
    return re.sub(r"\s+", " ", text).replace("&nbsp;", " ").strip()[:900]


def slugify(value):
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


class Command(BaseCommand):
    help = "Import the 3D Evolution catalogue and menu exactly as the shop publishes them."

    def add_arguments(self, parser):
        parser.add_argument("--dir", help="Read saved collection JSON from this directory instead of the network.")
        parser.add_argument("--clear", action="store_true", help="Delete the imported catalogue instead.")
        parser.add_argument("--stock", type=int, default=12, help="Stock to record for an available variant.")

    def handle(self, *args, **options):
        if options["clear"]:
            return self.clear()

        source = Path(options["dir"]) if options["dir"] else None
        # handle -> raw product, plus the menu placement the shop gives it
        products, placement = {}, {}
        for handle, label, subs in MENU:
            for raw in self.collection(handle, source):
                products[raw["handle"]] = raw
                placement.setdefault(raw["handle"], {"category": label, "brand": ""})
            for sub in subs:
                brand = SUB_LABELS.get(sub, sub.replace("-", " ").title())
                for raw in self.collection(sub, source):
                    products.setdefault(raw["handle"], raw)
                    entry = placement.setdefault(raw["handle"], {"category": label, "brand": ""})
                    if not entry["brand"]:
                        entry["brand"] = brand

        if not products:
            raise CommandError("No products were found in the shop's collections.")

        counts = {"products": 0, "variants": 0, "skipped": []}
        with transaction.atomic():
            categories = self.build_categories()
            for handle, raw in products.items():
                self.load_product(raw, placement[handle], categories, options["stock"], counts)
            self.build_shelves(source)

        self.stdout.write(self.style.SUCCESS(
            f"Imported {counts['products']} products and {counts['variants']} variants, "
            f"in the shop's own {len(MENU)} menu ranges."))
        for name, reason in counts["skipped"]:
            self.stdout.write(f"  skipped {name}: {reason}")

    def collection(self, handle, source):
        """Products the shop lists in one collection."""
        if source:
            path = source / f"{handle}.json"
            if not path.exists():
                return []
            payload = json.loads(path.read_text(encoding="utf-8"))
        else:
            request = urllib.request.Request(f"{SHOP}/collections/{handle}/products.json?limit=250",
                                             headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(request, timeout=60) as response:
                payload = json.loads(response.read().decode("utf-8"))
        return payload.get("products", [])

    def build_categories(self):
        """The menu, as a category tree the admin can also see."""
        categories = {}
        for order, (_, label, _) in enumerate(MENU):
            categories[label], _ = Category.objects.update_or_create(
                slug=slugify(label),
                defaults={"name": label, "parent": None, "is_active": True,
                          "show_in_navigation": False, "sort_order": order},
            )
        return categories

    def load_product(self, raw, place, categories, stock, counts):
        title = (raw.get("title") or "").strip()
        variants = [v for v in raw.get("variants", []) if v.get("price")]
        if not title or not variants:
            counts["skipped"].append((raw.get("handle", "?"), "no priced variant in the feed"))
            return
        prices = [int(round(float(v["price"]) * 100)) for v in variants]
        if max(prices) > MAX_PRICE_PAISE:
            counts["skipped"].append((title[:60], f"feed price of Rs {max(prices)/100:,.0f} is out of range"))
            return

        images = [image["src"] for image in raw.get("images", []) if image.get("src")]
        product, _ = Product.objects.update_or_create(
            slug=raw["handle"][:140],
            defaults={
                "name": title[:180],
                "category": place["category"],
                "category_ref": categories.get(place["category"]),
                "brand": place["brand"],
                "description": clean(raw.get("body_html")),
                "tags": list(raw.get("tags", []))[:12],
                "image_url": images[0] if images else "",
                "gallery_urls": images[1:6],
                "status": Product.Status.ACTIVE,
                "featured": False,
            },
        )
        counts["products"] += 1

        seen = set()
        for position, variant in enumerate(variants):
            option_one = (variant.get("option1") or "").strip()
            option_two = (variant.get("option2") or "").strip()
            if option_one.lower() == "default title":
                option_one = ""
            if (option_one, option_two) in seen:
                continue
            seen.add((option_one, option_two))
            compare = variant.get("compare_at_price")
            record, created = Variant.objects.update_or_create(
                product=product, option_one=option_one, option_two=option_two,
                defaults={
                    "sku": (variant.get("sku") or f"3DE-{variant['id']}")[:80],
                    "price_paise": int(round(float(variant["price"]) * 100)),
                    "compare_at_paise": int(round(float(compare) * 100)) if compare else None,
                    "weight_grams": variant.get("grams") or 0,
                    # The shop's own availability decides this, not a guess.
                    "stock_on_hand": stock if variant.get("available") else 0,
                    "is_active": True,
                    "sort_order": position,
                },
            )
            counts["variants"] += 1
            if created and record.stock_on_hand:
                StockMovement.objects.create(variant=record, delta=record.stock_on_hand,
                                             reason=StockMovement.Reason.RECEIVED, note="Imported opening stock")

    def build_shelves(self, source):
        """Only shelves the shop itself publishes, such as HOT SELLING."""
        for order, (handle, title) in enumerate([("hot-selling", "Hot selling"), ("tinkerx", "TinkerX")]):
            handles = [raw["handle"][:140] for raw in self.collection(handle, source)]
            members = list(Product.objects.filter(slug__in=handles)[:12])
            if not members:
                continue
            collection, _ = Collection.objects.update_or_create(
                slug=handle, defaults={"title": title, "is_active": True, "sort_order": order,
                                       "image_url": members[0].image_url})
            collection.products.set(members)
            collection.product_order = [product.id for product in members]
            collection.save(update_fields=["product_order"])
            # The shop marks these as its featured products.
            if handle == "hot-selling":
                Product.objects.filter(pk__in=[p.pk for p in members]).update(featured=True)

    def clear(self):
        with transaction.atomic():
            products = Product.objects.all()
            variants = Variant.objects.filter(product__in=products)
            blocked = StockMovement.objects.filter(variant__in=variants, order__isnull=False).count()
            if blocked:
                raise CommandError(f"{blocked} stock movements belong to real orders. Clear those orders first.")
            StockMovement.objects.filter(variant__in=variants).delete()
            for collection in Collection.objects.all():
                collection.products.clear()
            counts = (products.count(), variants.count())
            variants.delete()
            products.delete()
            Collection.objects.all().delete()
        self.stdout.write(self.style.SUCCESS(f"Removed {counts[0]} products and {counts[1]} variants."))
