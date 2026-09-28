"""Fold colour-sibling products into one product carrying colour variants.

The catalogue was imported one row per colour: "TinkerX PLA+ Red" and
"TinkerX PLA+ Blue" are separate products with separate URLs. A customer
choosing a colour should be choosing a variant of one product, which is what
the schema has always allowed (Variant.option_one / option_two) and what no
row yet uses.

The command is a dry run unless --apply is passed, and prints the same plan
either way so the change can be read before it is made.
"""
from django.core.management.base import BaseCommand
from django.utils.text import slugify
from django.db import transaction
from django.db.models import Count

from store.models import Product, Variant

# Colour words as the catalogue spells them, longest first so "Dark Grey" is
# taken before "Grey" and "Navy Blue" before "Blue".
COLOURS = {
    "amber yellow": "#f5b722", "army green": "#4b5320", "chocolate brown": "#5a3a22",
    "creamy ivory": "#f3e8d2", "dark grey": "#4a4a4a", "flamingo pink": "#f4869b",
    "fluorescent green": "#6cf24a", "forest green": "#1f5c37", "lemon yellow": "#f6e04b",
    "magenta pink": "#c9257e", "navy blue": "#1b2a52", "royal blue": "#1f43b5",
    "sky blue": "#79c4ef", "translucent orange": "#f08a3c", "translucent yellow": "#f2dd6a",
    "silk silver": "#c8c8cc", "silk gold": "#d3af52", "light grey": "#b9b9b9",
    "flamingo": "#f4869b", "magenta": "#c9257e", "beige": "#e3d6bd", "black": "#111111",
    "white": "#ffffff", "silver": "#c8c8cc", "orange": "#ef7d21", "purple": "#7a35b5",
    "yellow": "#f2c832", "green": "#2e8b३7".replace("३", "3"), "blue": "#2563c9",
    "brown": "#6b4423", "cyan": "#22b8cf", "gold": "#d3af52", "grey": "#8a8a8a",
    "ivory": "#f3e8d2", "teal": "#128f8b", "pink": "#ef6ea8", "red": "#d42a1e",
    "skin": "#e8c3a0",
}
ORDERED = sorted(COLOURS, key=len, reverse=True)

# A product whose name ends in one of these is not a colour sibling: the word
# describes the material, not a colourway that a swatch could stand for.
NOT_A_COLOUR_SUFFIX = ("filament", "wood")


def split_colour(name):
    """Return (base, colour) when a name ends in a colour, else (name, '').

    A tri-colour spool is named for the whole colourway — "Black Purple Gold"
    is one choice, not a Gold that happens to follow a Black Purple base — so
    the split is taken at the range name and everything after it is the value.
    """
    low = name.lower().strip()
    for marker in ("tri colour-", "tri colour ", "tri-colour-", "tri-colour "):
        at = low.find(marker)
        if at != -1:
            cut = at + len(marker)
            colour = name[cut:].strip(" -")
            return name[:cut].rstrip(" -"), colour
    if low.endswith(NOT_A_COLOUR_SUFFIX):
        return name, ""
    for colour in ORDERED:
        if low.endswith(" " + colour) or low.endswith("-" + colour):
            base = name[: len(name) - len(colour)].rstrip(" -")
            return base, name[len(name) - len(colour):]
    return name, ""


def normalise(base):
    """Flatten the spelling noise the import left behind ("Thinker X", "Solk",
    stray dashes and double spaces) so siblings group even when their names
    disagree. Shared so a family's key is the same whether it is derived from
    a sibling's name or from the survivor's after the merge renamed it."""
    tidy = " ".join(base.replace("Thinker X", "TinkerX").replace("Solk", "Silk").split())
    return tidy.replace("-", " ").replace("  ", " ").rstrip(" -").strip().lower()


def family_key(product):
    base, colour = split_colour(product.name)
    if not colour:
        return None
    return (product.category, normalise(base))


def families(products):
    groups = {}
    for product in products:
        key = family_key(product)
        if key:
            groups.setdefault(key, []).append(product)
    return {key: rows for key, rows in groups.items() if len(rows) > 1}


class Command(BaseCommand):
    help = "Fold colour-sibling products into one product with colour variants."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true",
                            help="Write the change. Without it the command only prints the plan.")
        parser.add_argument("--size", default="1kg",
                            help="Value for the size axis on filament variants (default: 1kg).")

    def handle(self, *args, **options):
        apply_it = options["apply"]
        size = options["size"]
        products = list(Product.objects.prefetch_related("variants").annotate(n=Count("variants")))
        groups = families(products)

        if not groups:
            self.stdout.write("No colour-sibling families found.")
            return

        absorbed_total = 0
        self.stdout.write(self.style.MIGRATE_HEADING(
            f"{len(groups)} families, {sum(len(v) for v in groups.values())} products\n"))

        for (category, base), rows in sorted(groups.items()):
            # The survivor keeps the shortest slug: it is the one the import
            # gave the family's plain handle, so it is the least surprising URL.
            rows.sort(key=lambda p: (len(p.slug), p.slug))
            keeper, absorbed = rows[0], rows[1:]
            absorbed_total += len(absorbed)
            keeper_base, _ = split_colour(keeper.name)
            new_name = " ".join(keeper_base.replace("Thinker X", "TinkerX").split()).rstrip("-").strip()

            slug = self._family_slug(keeper, new_name)
            moved, skipped = self._resolve(rows, keeper, size)

            self.stdout.write(self.style.HTTP_INFO(f"{category}: {new_name}"))
            self.stdout.write(f"  url     {keeper.slug}" + ("" if slug == keeper.slug else f"  -> {slug}"))
            for variant, colour, hexes, owner in moved:
                mark = "keep" if owner is keeper else "move"
                self.stdout.write(
                    f"    {mark}  {variant.sku:28} {size:>5} · {colour:<22} {hexes or '(no hex)':<8}"
                    f"  stock {variant.stock_on_hand}")
            for variant, colour, owner in skipped:
                self.stdout.write(self.style.WARNING(
                    f"    dupe  {variant.sku:28} {size:>5} · {colour:<22} "
                    f"stock {variant.stock_on_hand}  stays on {owner.slug}"))
            for product in absorbed:
                if any(owner is product for _, _, owner in skipped):
                    self.stdout.write(f"  leave   {product.slug}  (duplicate colour, untouched)")
                else:
                    self.stdout.write(f"  absorb  {product.slug}  -> draft")
            self.stdout.write("")

            if apply_it:
                with transaction.atomic():
                    self._merge(keeper, absorbed, new_name, slug, size, moved, skipped)

        verb = "Merged" if apply_it else "Would merge"
        self.stdout.write(self.style.SUCCESS(
            f"{verb} {absorbed_total} products into {len(groups)} variant products."))
        if not apply_it:
            self.stdout.write("Nothing was written. Re-run with --apply to make the change.")

    def _family_slug(self, keeper, new_name):
        """The family's own handle when it is free, otherwise the keeper's.

        Every colour URL in the family stops resolving regardless, so renaming
        the survivor to the clean handle costs one more redirect and buys a URL
        that still describes the product. A handle already in use is left alone
        rather than fought over.
        """
        wanted = slugify(new_name)[:140]
        if not wanted or wanted == keeper.slug:
            return keeper.slug
        taken = Product.objects.filter(slug=wanted).exclude(pk=keeper.pk).exists()
        return keeper.slug if taken else wanted

    def _resolve(self, rows, keeper, size):
        """Split the family's variants into those that can move and those that cannot.

        (product, option_one, option_two) is unique, so two rows of the same
        colour cannot both land on the keeper. The import left real duplicates
        behind - a "Thinker X" misspelling beside its "TinkerX" twin - and the
        one with stock is the one that belongs in the family. Its twin is left
        exactly where it is rather than being quietly discarded.
        """
        moved, skipped, claimed = [], [], {}
        ordered = sorted(rows, key=lambda p: (p is not keeper,
                                              -max((v.stock_on_hand for v in p.variants.all()), default=0)))
        for product in ordered:
            _, colour = split_colour(product.name)
            hexes = COLOURS.get(colour.lower(), "")
            for variant in product.variants.all():
                key = colour.lower()
                if key in claimed:
                    skipped.append((variant, colour, product))
                    continue
                claimed[key] = variant
                moved.append((variant, colour, hexes, product))
        moved.sort(key=lambda row: (row[3] is not keeper, row[1]))
        return moved, skipped

    def _merge(self, keeper, absorbed, new_name, slug, size, moved, skipped):
        gallery = list(keeper.gallery_urls or [])
        held_back = {owner.pk for _, _, owner in skipped}

        for variant, colour, hexes, owner in moved:
            variant.product = keeper
            variant.option_one = size
            variant.option_two = colour
            variant.color_hex = hexes
            variant.save(update_fields=["product", "option_one", "option_two", "color_hex"])
            # The absorbed photographs become the family's gallery, so choosing
            # a colour still has a picture of that colour to show.
            for url in [owner.image_url, *(owner.gallery_urls or [])]:
                if url and url not in gallery:
                    gallery.append(url)

        keeper.name = new_name
        keeper.slug = slug
        keeper.option_one_name = "Size"
        keeper.option_two_name = "Colour"
        keeper.gallery_urls = gallery[:12]
        keeper.save(update_fields=["name", "slug", "option_one_name", "option_two_name", "gallery_urls"])

        for product in absorbed:
            if product.pk in held_back:
                continue
            # Drafted rather than deleted: Variant and OrderItem are PROTECTed,
            # and a past order must keep resolving to the row it was placed on.
            product.status = Product.Status.DRAFT
            product.save(update_fields=["status"])
