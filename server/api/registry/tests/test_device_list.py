"""GET /devices: django-filter filters and ordering, and DRF's opt-in limit/offset pages."""
from datetime import timedelta

from django.utils import timezone
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from registry.filters import OptInLimitOffsetPagination

from registry.models import BlueprintVersion, Device, DevicePostprocessing, Mesh, PostprocessingBlueprint

from .helpers import RegistryTestCase

HEXED = 0x19BA4462


class DeviceListTestCase(RegistryTestCase):
    def setUp(self):
        super().setUp()
        self.owner = self.create_owner()
        self.mesh = self.create_mesh(self.owner, channel_id="A")
        self.other_mesh = self.create_mesh(self.owner, channel_id="B")
        now = timezone.now()
        rows = [
            # node, mesh, gateway, name, label, short name, heard minutes ago, discovered minutes ago
            (1, self.mesh, True, "Hilltop", None, "HILL", 5, 60),
            (2, self.mesh, False, None, "barn", None, None, 30),
            (3, self.mesh, False, None, None, None, 1, 90),
            (HEXED, self.other_mesh, True, "Valley", None, "VAL", 20, 120),
        ]
        self.devices = {}
        for node, mesh, gateway, name, label, short_name, heard, discovered in rows:
            create = self.create_gateway if gateway else self.create_node
            uuid = create(self.owner, mesh, device_id=node)["uuid"]
            Device.objects.filter(pk=uuid).update(
                name=name, label=label, short_name=short_name,
                last_seen=now - timedelta(minutes=heard) if heard is not None else None,
                discovered_at=now - timedelta(minutes=discovered),
            )
            self.devices[node] = uuid

    def get(self, **params):
        return self.client.get("/devices", params, **self.auth_headers(self.owner))

    def nodes(self, **params):
        resp = self.get(**params)
        self.assertEqual(resp.status_code, 200, resp.content)
        body = resp.json()
        return [d["node_id"] for d in (body["results"] if isinstance(body, dict) else body)]


class FilterTests(DeviceListTestCase):
    def test_each_filter_narrows_the_list(self):
        Device.objects.filter(pk=self.devices[2]).update(archive_enabled=True, is_allowed=False)
        blueprint = PostprocessingBlueprint.objects.create(name="b", owner_id=self.owner["id"])
        version = BlueprintVersion.objects.create(blueprint=blueprint, number=1)
        DevicePostprocessing.objects.create(device_id=self.devices[3], blueprint_version=version)
        mesh, other = self.mesh["id"], self.other_mesh["id"]
        cases = [
            # The default order is the name, ignoring case, with unnamed devices last.
            ({}, [2, 1, HEXED, 3]),
            ({"mesh_id": mesh}, [2, 1, 3]),
            ({"mesh_id__in": f"{mesh},{other}"}, [2, 1, HEXED, 3]),
            ({"mesh_id__not_in": mesh}, [HEXED]),
            ({"is_gateway": "true"}, [1, HEXED]),
            ({"is_gateway": "0"}, [2, 3]),
            ({"is_allowed": "false"}, [2]),
            ({"archive_enabled": "true"}, [2]),
            ({"has_postprocessing": "true"}, [3]),
            ({"has_postprocessing": "false"}, [2, 1, HEXED]),
            ({"is_gateway": "true", "mesh_id__not_in": other}, [1]),
            # Name, label and short name, ignoring case, and the node number as decimal or !hex.
            ({"search": "hill"}, [1]),
            ({"search": "ALLE"}, [HEXED]),
            ({"search": "barn"}, [2]),
            ({"search": "3"}, [3]),
            ({"search": "!19ba4462"}, [HEXED]),
            # Digits that are not a node number are searched as text only.
            ({"search": "²"}, []),
            ({"search": "9" * 5000}, []),
            ({"search": "!\u0661"}, []),
        ]
        for params, expected in cases:
            with self.subTest(params):
                self.assertEqual(self.nodes(**params), expected)

    def test_a_malformed_id_or_ordering_is_refused_naming_the_parameter(self):
        for name, value in [("mesh_id", "not-a-uuid"), ("mesh_id__in", "x,y"), ("telemetry_variant", "nope"), ("ordering", "firmware")]:
            with self.subTest(name):
                resp = self.get(**{name: value})
                self.assertEqual(resp.status_code, 400)
                self.assertIn(name, resp.json())


class OrderingTests(DeviceListTestCase):
    def test_each_ordering_in_both_directions(self):
        cases = [
            ("name", [2, 1, HEXED, 3]),
            # Unnamed devices come last in either direction.
            ("-name", [HEXED, 1, 2, 3]),
            # A device never heard since its discovery sorts by when it was discovered.
            ("last_seen", [2, HEXED, 1, 3]),
            ("-last_seen", [3, 1, HEXED, 2]),
            ("node_id", [1, 2, 3, HEXED]),
            ("-node_id", [HEXED, 3, 2, 1]),
            ("-name,node_id", [HEXED, 1, 2, 3]),
        ]
        for ordering, expected in cases:
            with self.subTest(ordering):
                self.assertEqual(self.nodes(ordering=ordering), expected)

    def test_ties_break_on_the_id_so_pages_never_overlap(self):
        Device.objects.filter(pk__in=self.devices.values()).update(name="Same", label=None)

        pages = [self.nodes(ordering="name", limit=1, offset=offset) for offset in range(4)]

        self.assertEqual(sorted(n for page in pages for n in page), sorted(self.devices))


class PageTests(DeviceListTestCase):
    def test_a_page_holds_its_slice_the_total_and_links_and_no_limit_is_the_whole_list(self):
        body = self.get(limit=2, offset=1, ordering="node_id").json()

        self.assertEqual(set(body), {"count", "next", "previous", "results"})
        self.assertEqual(([d["node_id"] for d in body["results"]], body["count"]), ([2, 3], 4))
        self.assertIn("offset=3", body["next"])
        self.assertEqual(self.get(limit=1, is_gateway="true").json()["count"], 2)
        self.assertEqual(len(self.get().json()), 4)
        # A limit above 500 is capped rather than refused.
        self.assertEqual(len(self.get(limit=10_000).json()["results"]), 4)
        request = Request(APIRequestFactory().get("/", {"limit": 10_000}))
        self.assertEqual(OptInLimitOffsetPagination().get_limit(request), 500)

    def test_the_count_leaves_out_what_a_viewer_may_not_see(self):
        Mesh.objects.filter(pk=self.mesh["id"]).update(is_public=True)
        Device.objects.filter(pk=self.devices[2]).update(is_allowed=False)
        viewer = self.create_owner(name="Viewer", email="viewer@example.com")

        page = self.client.get("/devices", {"limit": 10}, **self.auth_headers(viewer)).json()

        self.assertEqual((page["count"], sorted(d["node_id"] for d in page["results"])), (2, [1, 3]))
        # Filtering on the archive does not reveal whether another owner's devices are archived.
        archived = self.client.get("/devices", {"archive_enabled": "false"}, **self.auth_headers(viewer)).json()
        self.assertEqual(archived, [])
