"""Create the first staff account, once, from the environment.

A freshly provisioned host has no users, so nobody can sign in to the staff
dashboard. This creates one from DJANGO_SUPERUSER_USERNAME and
DJANGO_SUPERUSER_PASSWORD when both are set.

It is safe to run on every boot: if the account already exists it is left
exactly as it is, so changing the password in the dashboard is not undone by
the next deploy, and an unset password never locks anybody out.
"""

import os

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Create the first staff account from the environment, if it does not exist."

    def handle(self, *args, **options):
        username = os.getenv("DJANGO_SUPERUSER_USERNAME", "").strip()
        password = os.getenv("DJANGO_SUPERUSER_PASSWORD", "")

        if not username or not password:
            self.stdout.write(
                "DJANGO_SUPERUSER_USERNAME and DJANGO_SUPERUSER_PASSWORD are not both "
                "set; no staff account created."
            )
            return

        User = get_user_model()
        if User.objects.filter(username=username).exists():
            self.stdout.write(f"Staff account {username!r} already exists; leaving it alone.")
            return

        User.objects.create_superuser(
            username=username,
            email=os.getenv("DJANGO_SUPERUSER_EMAIL", ""),
            password=password,
        )
        self.stdout.write(self.style.SUCCESS(f"Created staff account {username!r}."))
