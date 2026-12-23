"""Turn a copy of the store into one that is safe to show in public.

The catalogue is imported from the real shop, so a database seeded from it
carries two things that do not belong in a portfolio or demo deployment: the
owner's real contact details, and product photographs hot-linked to the live
shop's Shopify CDN. The first publishes somebody's business address on a site
they did not agree to; the second breaks the day they reorganise their
storefront, because nothing here holds a copy of those files.

This command fixes both. Contact details, policy text and branch addresses are
replaced with obvious placeholders, and every remote image is downloaded once
into MEDIA_ROOT and re-pointed at the local copy.

It is deliberately a separate command rather than a setting: a flag read at
request time would have to be right on every deploy forever, whereas this
rewrites the rows once and the result is a database that simply has no real
details in it. Run it against the demo database only -- against production it
would overwrite the owner's real settings.

    python manage.py demo_mode              # placeholders and local images
    python manage.py demo_mode --dry-run    # say what would change, change nothing

Running it twice is safe: details are already placeholders and images already
downloaded are left alone.
"""

import hashlib
import mimetypes
import os
from pathlib import Path
from urllib.parse import urlparse

import requests
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from store.models import (
    BlogPost,
    Brand,
    Category,
    HomeBanner,
    Product,
    ServicePage,
    StoreLocation,
    StoreSettings,
    Variant,
)

# Where mirrored artwork is written, under MEDIA_ROOT. Its own folder so the
# demo copies are never confused with pictures staff uploaded themselves, and
# so clearing them is one directory rather than a query.
DEMO_FOLDER = "demo"

# The fields holding one image address each. Every one of them is a plain
# CharField or URLField on the model named first.
SINGLE_IMAGE_FIELDS = [
    (Product, "image_url"),
    (Variant, "image_url"),
    (Category, "image_url"),
    (Brand, "logo_url"),
    (BlogPost, "image_url"),
    (HomeBanner, "image_url"),
    (ServicePage, "hero_image_url"),
]

# The fields holding a list of image addresses.
GALLERY_FIELDS = [
    (Product, "gallery_urls"),
    (Variant, "gallery_urls"),
]

# What the real details become. Obviously fake on sight: a visitor should never
# wonder whether the address on a demo is somewhere they could turn up at.
PLACEHOLDER_SETTINGS = {
    "contact_email": "hello@example.com",
    "contact_phone": "+91 00000 00000",
    "whatsapp_number": "",
    "map_url": "",
    "gst_number": "00AAAAA0000A1Z0",
    "store_address": "1 Example Street\nDemo City, Tamil Nadu 600001",
    "footer_tagline": "Demo storefront. Not a real shop, and nothing here can be bought.",
}

# Real strings that appear inside the policy prose, with what replaces them.
# The policies are free text written by the owner, so there is no field to
# clear -- the details have to be found inside the sentences.
TEXT_REPLACEMENTS = [
    ("11L Saint Thomas Road, Palayamkottai, Tirunelveli, Tamil Nadu 627002, India",
     "1 Example Street, Demo City, Tamil Nadu 600001, India"),
    ("11L Saint Thomas Road, Palayamkottai, Tirunelveli, Tamil Nadu 627002",
     "1 Example Street, Demo City, Tamil Nadu 600001"),
    ("3devolution.in@gmail.com", "hello@example.com"),
    ("a unit of Wyngroups", "a demonstration storefront"),
    ("is a unit of Wyngroups", "is a demonstration storefront"),
    ("the courts at Tirunelveli, Tamil Nadu", "the courts at Demo City, Tamil Nadu"),
]

POLICY_FIELDS = ["privacy_policy", "terms", "return_policy", "shipping_policy"]

# A branch is a real place with a real address, so demo rows get the same
# treatment as the shop's own details rather than being deleted: a portfolio
# should still show that the Location page works.
PLACEHOLDER_LOCATION = {
    "address": "1 Example Street",
    "city": "Demo City",
    "state": "Tamil Nadu",
    "pincode": "600001",
    "contact_phone": "+91 00000 00000",
    "contact_email": "hello@example.com",
    "map_url": "",
}


class Command(BaseCommand):
    help = "Replace real contact details with placeholders and mirror remote images locally."

    def add_arguments(self, parser):
        parser.add_argument(
            "--details-only", action="store_true",
            help="Only rewrite contact details and policy text; leave images where they are.",
        )
        parser.add_argument(
            "--images-only", action="store_true",
            help="Only mirror remote images; leave contact details alone.",
        )
        parser.add_argument(
            "--dry-run", action="store_true",
            help="Report what would change without writing anything or downloading.",
        )
        parser.add_argument(
            "--timeout", type=float, default=20.0,
            help="Seconds to wait for each image download (default 20).",
        )

    def handle(self, *args, **options):
        if options["details_only"] and options["images_only"]:
            raise CommandError("--details-only and --images-only ask for opposite things.")
        self.dry_run = options["dry_run"]
        if self.dry_run:
            self.stdout.write("Dry run: nothing will be written.")

        if not options["images_only"]:
            self.scrub_details()
        if not options["details_only"]:
            self.mirror_images(options["timeout"])

    # ---- details ----

    def scrub_details(self):
        store = StoreSettings.current()
        changed = []
        for field, value in PLACEHOLDER_SETTINGS.items():
            if getattr(store, field) != value:
                changed.append(field)
                setattr(store, field, value)
        for field in POLICY_FIELDS:
            text = getattr(store, field) or ""
            for real, placeholder in TEXT_REPLACEMENTS:
                text = text.replace(real, placeholder)
            if text != (getattr(store, field) or ""):
                changed.append(field)
                setattr(store, field, text)
        if changed and not self.dry_run:
            store.save()
        self.stdout.write(
            f"Store details: {len(changed)} field(s) replaced"
            + (f" ({', '.join(changed)})." if changed else " -- already placeholders.")
        )

        locations = 0
        for location in StoreLocation.objects.all():
            if all(getattr(location, f) == v for f, v in PLACEHOLDER_LOCATION.items()):
                continue
            for field, value in PLACEHOLDER_LOCATION.items():
                setattr(location, field, value)
            if not self.dry_run:
                location.save()
            locations += 1
        self.stdout.write(f"Branch addresses: {locations} replaced.")

    # ---- images ----

    def mirror_images(self, timeout):
        self.target = Path(settings.MEDIA_ROOT) / DEMO_FOLDER
        if not self.dry_run:
            self.target.mkdir(parents=True, exist_ok=True)
        self.timeout = timeout
        self.session = requests.Session()
        # Shopify's CDN serves a 403 to a client with no user agent at all.
        self.session.headers["User-Agent"] = "3d-evolution-demo-mode/1.0"
        self.downloaded = 0
        self.reused = 0
        self.failed = []

        rewritten = 0
        for model, field in SINGLE_IMAGE_FIELDS:
            for row in model.objects.exclude(**{field: ""}).iterator():
                local = self.localise(getattr(row, field))
                if local and local != getattr(row, field):
                    setattr(row, field, local)
                    if not self.dry_run:
                        row.save(update_fields=[field])
                    rewritten += 1

        for model, field in GALLERY_FIELDS:
            for row in model.objects.iterator():
                urls = getattr(row, field) or []
                if not urls:
                    continue
                localised = [self.localise(url) or url for url in urls]
                if localised != urls:
                    setattr(row, field, localised)
                    if not self.dry_run:
                        row.save(update_fields=[field])
                    rewritten += 1

        self.stdout.write(
            f"Images: {self.downloaded} downloaded, {self.reused} already local, "
            f"{rewritten} record(s) re-pointed."
        )
        if self.failed:
            self.stdout.write(self.style.WARNING(
                f"{len(self.failed)} image(s) could not be fetched and were left pointing "
                f"at the remote host:"
            ))
            for url, reason in self.failed[:10]:
                self.stdout.write(f"  {url} -- {reason}")
            if len(self.failed) > 10:
                self.stdout.write(f"  ... and {len(self.failed) - 10} more.")

    def localise(self, url):
        """Return a local path for a remote image, downloading it the first time.

        A URL that is already local is returned unchanged, so the command can be
        run again without re-fetching anything. A download that fails returns
        None, which leaves the record pointing where it did: a demo with one
        missing picture beats a demo with a broken record.
        """
        url = (url or "").strip()
        if not url or not url.lower().startswith(("http://", "https://")):
            return url or None

        name = self.local_name(url)
        destination = self.target / name
        served = f"/{settings.MEDIA_URL.strip('/')}/{DEMO_FOLDER}/{name}"
        if destination.exists():
            self.reused += 1
            return served
        if self.dry_run:
            self.downloaded += 1
            return served

        try:
            response = self.session.get(url, timeout=self.timeout, stream=True)
            response.raise_for_status()
            # Written beside the target and moved into place, so an interrupted
            # download never leaves a truncated file that a later run trusts.
            partial = destination.with_suffix(destination.suffix + ".part")
            with open(partial, "wb") as handle:
                for chunk in response.iter_content(64 * 1024):
                    handle.write(chunk)
            os.replace(partial, destination)
        except Exception as error:  # network, HTTP status, disk
            self.failed.append((url, str(error)[:120]))
            return None

        self.downloaded += 1
        return served

    def local_name(self, url):
        """A stable filename for a URL: same address, same file, every run."""
        digest = hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]
        path = urlparse(url).path
        extension = Path(path).suffix.lower()
        if extension not in {".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif", ".svg"}:
            extension = mimetypes.guess_extension(
                mimetypes.guess_type(path)[0] or "image/jpeg"
            ) or ".jpg"
        return f"{digest}{extension}"
