import time

import structlog
from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import close_old_connections

from django.utils import timezone

from registry.data_lifecycle import purge_due_deletions, recheck_done_deletions, run_pass
from registry.data_store import get_data_store

log = structlog.get_logger()

# Between passes, deletions a superuser brought forward, or that failed, are run this often.
DELETION_CHECK_SECONDS = 60
# Done deletions are repeated this often, starting when the worker starts.
RECHECK_SECONDS = 24 * 3600


class Command(BaseCommand):
    help = (
        "Send terms renewal notices, pause owners and sources whose terms lapsed, delete readings "
        "whose grace period ended, and expire archived readings with no mesh. Loops unless --once, "
        "repeating the deletions done in the last week once a day."
    )

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Run one pass and exit.")

    def handle(self, *args, once: bool, **options):
        next_pass = next_recheck = 0.0
        while True:
            if not once and time.monotonic() >= next_recheck:
                next_recheck = time.monotonic() + RECHECK_SECONDS
                self._recheck()
            if not once and time.monotonic() < next_pass:
                self._purge()
                time.sleep(min(DELETION_CHECK_SECONDS, max(0.0, next_pass - time.monotonic())))
                continue
            next_pass = time.monotonic() + settings.DATA_LIFECYCLE_INTERVAL_SECONDS
            try:
                result = run_pass()
                log.info("Data lifecycle pass", **result)
                if once:
                    self.stdout.write(", ".join(f"{k}={v}" for k, v in result.items()))
            except Exception as e:
                if once:
                    raise
                log.warning("Data lifecycle pass failed", error=str(e))
                # Drop a connection Postgres closed, or every later pass reuses it and fails.
                close_old_connections()
            if once:
                # Closed here, or the client's finaliser fails during interpreter shutdown.
                get_data_store().close()
                return
            time.sleep(min(DELETION_CHECK_SECONDS, settings.DATA_LIFECYCLE_INTERVAL_SECONDS))

    @staticmethod
    def _purge() -> None:
        try:
            done = purge_due_deletions(timezone.now())
            if done:
                log.info("Data deletions done between passes", deletions_done=done)
        except Exception as e:
            log.warning("Data deletion check failed", error=str(e))
            close_old_connections()

    @staticmethod
    def _recheck() -> None:
        try:
            rechecked = recheck_done_deletions(timezone.now())
            log.info("Done data deletions repeated", deletions_rechecked=rechecked)
        except Exception as e:
            log.warning("Data deletion recheck failed", error=str(e))
            close_old_connections()
