"""Who may call each API route, checked on every route at once.

Routes are read from the URL configuration, so a new endpoint is checked without being added
here: it must refuse anonymous callers unless it is listed as public, and a route listed for
operators or superusers must refuse a plain owner. What each role then sees is tested with the
feature.
"""
import os
import re
from unittest.mock import patch

from django.core.cache import cache
from django.test import override_settings
from django.urls import URLPattern, URLResolver, get_resolver
from django.utils import timezone

from registry.auth import hash_api_key
from registry.models import Owner, OwnerRole

from .helpers import RegistryTestCase

METHODS = ("get", "post", "put", "patch", "delete")
SAMPLES = {"uuid": "00000000-0000-0000-0000-000000000000", "int": "1", "str": "x", "slug": "x", "path": "x"}

# Routes an anonymous caller may use. A public mesh's routes answer 404 for a private or unknown one.
PUBLIC = {
    ("GET", "health"), ("GET", "metrics"), ("GET", "terms"), ("GET", "protocols"),
    ("GET", "owners"), ("POST", "owners"), ("GET", "owners/<uuid:owner_id>"),
    ("GET", "owners/csrf-cookie"), ("POST", "owners/login"), ("POST", "owners/logout"),
    ("POST", "owners/request-password-reset"), ("POST", "owners/reset-password"), ("GET", "owners/verify-email"),
    ("GET", "meshes"), ("GET", "meshes/<uuid:mesh_id>"), ("GET", "meshes/<uuid:mesh_id>/devices"),
    ("GET", "meshes/<uuid:mesh_id>/links"), ("GET", "meshes/<uuid:mesh_id>/traceroutes"),
    ("GET", "readings/devices/<uuid:device_uuid>/latest"), ("GET", "readings/devices/<uuid:device_uuid>/alarms"),
    ("GET", "readings/devices/<uuid:device_uuid>/traffic"),
    ("GET", "readings/meshes/<uuid:mesh_id>/nodes/<int:node_id>/latest"),
    ("GET", "readings/meshes/<uuid:mesh_id>/nodes/<int:node_id>/traffic"),
    ("GET", "readings/meshes/<uuid:mesh_id>/stats"), ("GET", "readings/meshes/<uuid:mesh_id>/alarms"),
    ("GET", "readings/meshes/<uuid:mesh_id>/alarms/daily"),
    ("GET", "readings/meshes/<uuid:mesh_id>/uptime"), ("GET", "plans"),
}

OPERATOR, SUPERUSER = "operator", "superuser"
# Routes a plain owner is refused, and the least role that may use them.
STAFF = {
    **{
        (method, route): OPERATOR
        for method, route in [
            ("GET", "sources"), ("POST", "sources"), ("GET", "sources/terms"), ("GET", "sources/<uuid:source_id>"),
            ("PUT", "sources/<uuid:source_id>"), ("DELETE", "sources/<uuid:source_id>"),
            ("POST", "sources/<uuid:source_id>/terms-acceptance"), ("POST", "sources/<uuid:source_id>/restart"),
            ("GET", "sinks"), ("POST", "sinks"), ("GET", "sinks/terms"), ("GET", "sinks/<uuid:sink_id>"),
            ("PUT", "sinks/<uuid:sink_id>"), ("DELETE", "sinks/<uuid:sink_id>"),
            ("POST", "sinks/<uuid:sink_id>/credentials"), ("POST", "sinks/<uuid:sink_id>/terms-acceptance"),
        ]
    },
    **{
        (method, route): SUPERUSER
        for method, route in [
            ("GET", "status/email"),
            ("GET", "operator-requests"), ("GET", "operator-requests/<uuid:request_id>"),
            ("PUT", "operator-requests/<uuid:request_id>"),
            ("PUT", "owners/<uuid:owner_id>"), ("DELETE", "owners/<uuid:owner_id>"),
            ("GET", "data-deletions"), ("POST", "data-deletions/<uuid:deletion_id>/run"),
            ("GET", "postprocessing-backfills"), ("PUT", "postprocessing-backfills/<uuid:backfill_id>"),
            ("POST", "postprocessing-backfills/<uuid:backfill_id>/claim"),
            ("POST", "measurements"), ("PUT", "measurements/<uuid:measurement_id>"),
            ("DELETE", "measurements/<uuid:measurement_id>"),
            ("PUT", "telemetry-variants/<uuid:telemetry_variant_id>"),
            ("DELETE", "telemetry-variants/<uuid:telemetry_variant_id>"),
            ("PUT", "telemetry-variants/<uuid:telemetry_variant_id>/measurements/<uuid:link_id>"),
            ("PATCH", "plans/<slug:plan_code>"),
            ("GET", "owners/<uuid:owner_id>/plan"), ("PUT", "owners/<uuid:owner_id>/plan"),
            ("DELETE", "owners/<uuid:owner_id>/plan"),
            ("GET", "plan-requests"), ("GET", "plan-requests/<uuid:request_id>"),
            ("PUT", "plan-requests/<uuid:request_id>"), ("GET", "plan-limit-hits"),
        ]
    },
}


def api_routes(urlconf="api_project.urls_all"):
    """(method, route pattern, path with placeholder values) for every DRF view method."""
    found = []

    def walk(patterns, prefix):
        for entry in patterns:
            if isinstance(entry, URLResolver):
                walk(entry.url_patterns, prefix + str(entry.pattern))
            elif isinstance(entry, URLPattern):
                view = getattr(entry.callback, "cls", None)
                if view is None:
                    continue
                route = prefix + str(entry.pattern)
                path = "/" + re.sub(r"<(?:(\w+):)?\w+>", lambda m: SAMPLES[m.group(1) or "str"], route)
                found.extend((method.upper(), route, path) for method in METHODS if hasattr(view, method))

    walk(get_resolver(urlconf).url_patterns, "")
    return found


@override_settings(ROOT_URLCONF="api_project.urls_all")
class RouteAccessTests(RegistryTestCase):
    def setUp(self):
        super().setUp()
        # Sink routes exist only with a broker to serve them.
        broker = patch.dict(os.environ, {"REGISTRY__EMQX_API_URL": "https://emqx.test/api/v5"})
        broker.start()
        self.addCleanup(broker.stop)

    def call(self, method, path, key=None):
        # Every call starts unthrottled, as the only one from its caller.
        cache.clear()
        headers = self.auth_headers(key) if key else {}
        return getattr(self.client, method.lower())(path, {}, format="json", **headers).status_code

    def caller(self, role=None) -> str:
        """A fresh verified owner's key, so no call can be affected by another (a rotated or deleted key)."""
        key = f"key-{Owner.objects.count()}"
        owner = Owner.objects.create_user(
            email=f"{key}@example.com", name="Caller", api_key_hash=hash_api_key(key),
            is_active=True, email_verified_at=timezone.now(),
        )
        if role == OPERATOR:
            owner.role = OwnerRole.OPERATOR
        elif role == SUPERUSER:
            owner.is_superuser = True
        owner.save()
        return key

    def test_the_tables_only_name_routes_that_exist(self):
        routes = {(method, route) for method, route, _ in api_routes()}
        self.assertEqual(PUBLIC - routes, set())
        self.assertEqual(set(STAFF) - routes, set())

    def test_anonymous_callers_are_refused_everywhere_but_the_public_routes(self):
        for method, route, path in api_routes():
            with self.subTest(f"{method} {route}"):
                status = self.call(method, path)
                if (method, route) in PUBLIC:
                    self.assertNotIn(status, (401, 403))
                    self.assertLess(status, 500)
                else:
                    self.assertEqual(status, 401)

    def test_every_route_a_plain_owner_is_refused_is_in_the_staff_table(self):
        # Otherwise a new staff-only route would pass the anonymous check and never reach the role check.
        for method, route, path in api_routes():
            if (method, route) in PUBLIC or (method, route) in STAFF:
                continue
            with self.subTest(f"{method} {route}"):
                self.assertNotEqual(self.call(method, path, self.caller()), 403)

    def test_staff_routes_refuse_a_plain_owner_and_let_their_role_through(self):
        for (method, route), role in STAFF.items():
            path = next(p for m, r, p in api_routes() if (m, r) == (method, route))
            with self.subTest(f"{method} {route}"):
                self.assertEqual(self.call(method, path, self.caller()), 403)
                self.assertNotEqual(self.call(method, path, self.caller(role)), 403)
                if role == OPERATOR:
                    self.assertNotEqual(self.call(method, path, self.caller(SUPERUSER)), 403)
                else:
                    self.assertEqual(self.call(method, path, self.caller(OPERATOR)), 403)
