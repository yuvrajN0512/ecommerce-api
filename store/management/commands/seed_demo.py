"""Load the catalogue into an empty database.

A freshly provisioned host starts with no rows, so the storefront would show a
shop with nothing in it. This loads the catalogue fixture the first time and
then stands aside: if any product already exists it does nothing, so a restart
or a redeploy never overwrites what staff have changed in the admin.

The fixture holds products, variants, categories, collections, banners and the
store settings. It deliberately holds no orders, customers or accounts.
"""

from django.core.management import call_command
from django.core.management.base import BaseCommand

from store.models import Product


class Command(BaseCommand):
    help = "Load the demo catalogue, but only into an empty database."

    def add_arguments(self, parser):
        parser.add_argument(
            "--force",
            action="store_true",
            help="Load even when products exist, overwriting rows that share an id.",
        )

    def handle(self, *args, **options):
        existing = Product.objects.count()
        if existing and not options["force"]:
            self.stdout.write(f"Catalogue already has {existing} products; leaving it alone.")
            return
        call_command("loaddata", "demo_catalogue", verbosity=0)
        self.stdout.write(self.style.SUCCESS(f"Loaded the catalogue: {Product.objects.count()} products."))
