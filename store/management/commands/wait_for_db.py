"""Wait for the database to accept connections before the app carries on.

A host provisions the database and the application at the same time, and a
managed PostgreSQL instance is usually the slower of the two. The container
would otherwise run `migrate` against a database that is not listening yet,
fail, and exit — which reads as a deployment failure rather than as the
ordinary race it is.

This retries for a bounded time and then gives up loudly, so a genuine
misconfiguration still fails the deploy instead of hanging forever.
"""

import time

from django.core.management.base import BaseCommand, CommandError
from django.db import connections
from django.db.utils import OperationalError


class Command(BaseCommand):
    help = "Block until the default database answers, or fail after a timeout."

    def add_arguments(self, parser):
        parser.add_argument("--timeout", type=int, default=90, help="Seconds to keep trying.")
        parser.add_argument("--interval", type=float, default=2.0, help="Seconds between attempts.")

    def handle(self, *args, **options):
        deadline = time.monotonic() + options["timeout"]
        attempt = 0
        last_error = None

        while time.monotonic() < deadline:
            attempt += 1
            try:
                connections["default"].cursor().close()
            except OperationalError as error:
                last_error = error
                self.stdout.write(f"Database not ready (attempt {attempt}); waiting…")
                time.sleep(options["interval"])
                continue
            self.stdout.write(self.style.SUCCESS(f"Database ready after {attempt} attempt(s)."))
            return

        raise CommandError(
            f"Database did not answer within {options['timeout']}s. Last error: {last_error}"
        )
