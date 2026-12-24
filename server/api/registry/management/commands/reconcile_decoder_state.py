"""Bring the decoder's gateway keys and rejected nodes back in line with the registry.

Each data lifecycle pass does this too; run it by hand after an incident to repair
straight away.

  python manage.py reconcile_decoder_state
"""
from django.core.management.base import BaseCommand

from registry import decoder_state


class Command(BaseCommand):
    help = "Publish the gateway keys and node rejections the decoder lacks, and retract the ones it should not have."

    def handle(self, *args, **options):
        counts = decoder_state.reconcile()
        self.stdout.write(", ".join(f"{name}={count}" for name, count in counts.items()))
