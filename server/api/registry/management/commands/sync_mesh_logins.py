from django.core.management.base import BaseCommand, CommandError

from registry.emqx_client import get_emqx_client
from registry.models import Mesh


class Command(BaseCommand):
    help = (
        "Reconcile EMQX with the meshes' broker logins in Postgres: re-apply each one, with the password "
        "its owner already has, and remove logins in this instance's namespace that no mesh owns. Run "
        "after EMQX is redeployed."
    )

    def add_arguments(self, parser):
        parser.add_argument("--check", action="store_true", help="Report differences without changing EMQX.")

    def handle(self, *args, check: bool, **options):
        client = get_emqx_client()
        problem = client.authorization_problem()
        if problem:
            raise CommandError(f"{problem}. Run sync_sinks --install-authz first.")
        users, rules = client.managed_mesh_ids()
        wanted = {str(mesh.id): mesh for mesh in Mesh.objects.filter(broker_password__isnull=False)}
        missing = sorted(set(wanted) - (users & rules))
        orphaned = sorted((users | rules) - set(wanted))
        for mesh_id in missing:
            self.stdout.write(f"missing in EMQX: {mesh_id}")
        for mesh_id in orphaned:
            self.stdout.write(f"orphaned in EMQX: {mesh_id}")

        if check:
            if missing or orphaned:
                raise CommandError(f"{len(missing)} missing, {len(orphaned)} orphaned")
            self.stdout.write("EMQX matches the registry")
            return

        for mesh_id, mesh in wanted.items():
            client.apply_mesh_login(mesh_id, mesh.broker_password)
        for mesh_id in orphaned:
            client.delete_mesh_login(mesh_id)
        self.stdout.write(f"Applied {len(wanted)} login(s), removed {len(orphaned)} orphan(s)")
