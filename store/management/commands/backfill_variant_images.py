"""Give each colour variant the photographs its own product used to carry.

merge_colour_variants folded a family of colour products into one, which left
every colourway pointing at the survivor's single image. The absorbed products
were drafted rather than deleted, so each colour's photograph is still on the
row it came from: this matches them back up by family and colour.

A dry run unless --apply is passed.
"""
from django.core.management.base import BaseCommand
from django.db import transaction

from store.models import Product, Variant
from store.management.commands.merge_colour_variants import family_key, normalise, split_colour


def shots_of(product):
    """Every photograph a product holds, cover first and no repeats."""
    cover = product.image_url or (product.image.url if product.image else "")
    out = []
    for url in [cover, *(product.gallery_urls or [])]:
        if url and url not in out:
            out.append(url)
    return out


class Command(BaseCommand):
    help = "Point each colour variant at the photographs of its own colourway."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true",
                            help="Write the change. Without it the command only prints the plan.")

    def handle(self, *args, **options):
        apply_it = options["apply"]

        # Every product, drafted or not, indexed by the family and colour it
        # represents. The drafted siblings are the ones holding the pictures.
        source, claimed = {}, {}
        for product in Product.objects.all():
            key = family_key(product)
            if not key:
                continue
            _, colour = split_colour(product.name)
            shots = shots_of(product)
            source.setdefault((key, colour.lower()), shots)
            # Which URLs belong to a sibling, so the survivor's own can be told
            # apart from the wall the merge appended to it.
            claimed.setdefault(key, set()).update(shots)

        matched, own = [], []
        for variant in Variant.objects.select_related("product").exclude(option_two=""):
            product = variant.product
            # The survivor was renamed to the family base, so deriving its key
            # from split_colour finds no colour to strip. Normalising the whole
            # name gives the same key its drafted siblings produced.
            key = family_key(product) or (product.category, normalise(product.name))
            shots = source.get((key, variant.option_two.lower()))
            if shots:
                matched.append((variant, shots))
            else:
                # No sibling holds this colour, which means it is the colour the
                # survivor itself was. Its gallery is the wall the merge built
                # from the whole family, so its own shots are the ones no
                # sibling claims — everything else is another colour.
                taken = claimed.get(key, set())
                mine = [url for url in shots_of(product) if url not in taken]
                own.append((variant, mine or shots_of(product)[:1]))

        for variant, shots in matched:
            self.stdout.write(
                f"  {variant.product.slug:26} {variant.option_two:<22} "
                f"{len(shots)} shots  ...{shots[0][-30:]}")
        for variant, shots in own:
            note = f"{len(shots)} shots  ...{shots[0][-30:]}" if shots else "no images at all"
            self.stdout.write(
                f"  {variant.product.slug:26} {variant.option_two:<22} {note}  (survivor's own)")

        writes = [(v, shots) for v, shots in [*matched, *own] if shots]
        blank = [v for v, shots in own if not shots]
        self.stdout.write("")
        if apply_it:
            with transaction.atomic():
                for variant, shots in writes:
                    variant.image_url = shots[0]
                    variant.gallery_urls = shots
                    variant.save(update_fields=["image_url", "gallery_urls"])
            self.stdout.write(self.style.SUCCESS(
                f"Set images on {len(writes)} variants ({len(blank)} had none to take)."))
        else:
            self.stdout.write(
                f"Would set images on {len(writes)} variants ({len(blank)} have none to take).")
            self.stdout.write("Nothing was written. Re-run with --apply to make the change.")
