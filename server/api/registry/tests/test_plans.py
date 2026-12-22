"""Plans hold each account to its limits, owners ask for higher ones, and superusers grant them."""
from datetime import timedelta
from unittest.mock import patch

from django.core import mail
from django.test import override_settings
from django.utils import timezone

from registry import emailing, plans
from registry.management.commands.consume_device_sightings import Command as Sightings
from registry.models import AccountPlan, Device, Plan, PlanRequest

from .helpers import RegistryTestCase

LIMITED = override_settings(PLAN_LIMITS_ENABLED=True)


class PlanTestCase(RegistryTestCase):
    def setUp(self):
        super().setUp()
        self.owner = self.create_owner(name="Owner", email="plan-owner@example.com")
        self.admin = self.create_owner(name="Admin", email="plan-admin@example.com")
        self.promote_to_superuser(self.admin)
        mail.outbox.clear()

    def owner_row(self):
        from registry.models import Owner

        return Owner.objects.get(pk=self.owner["id"])

    def new_mesh(self, owner=None, channel_id="X"):
        return self.client.post(
            "/meshes", {"channel_id": channel_id, "psk_b64": "AAAA", "terms_version": self.mesh_terms_version()},
            format="json", **self.auth_headers(owner or self.owner),
        )

    def mesh_terms_version(self):
        from .helpers import MESH_TERMS

        return MESH_TERMS["terms_version"]


class PlanLimitTests(PlanTestCase):
    def test_nothing_is_limited_while_limits_are_off(self):
        self.assertEqual(self.new_mesh(channel_id="A").status_code, 201)
        self.assertEqual(self.new_mesh(channel_id="B").status_code, 201)

    @LIMITED
    def test_free_allows_one_mesh(self):
        self.assertEqual(self.new_mesh(channel_id="A").status_code, 201)

        resp = self.new_mesh(channel_id="B")

        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.json()["code"], "plan_limit")
        self.assertEqual((resp.json()["limit"], resp.json()["max"], resp.json()["plan"]), ("meshes", 1, "free"))

    @LIMITED
    def test_superusers_are_never_limited(self):
        self.assertEqual(self.new_mesh(owner=self.admin, channel_id="A").status_code, 201)
        self.assertEqual(self.new_mesh(owner=self.admin, channel_id="B").status_code, 201)

    @LIMITED
    def test_free_allows_five_active_devices(self):
        mesh = self.new_mesh().json()
        for node in range(1, 6):
            self.create_node(self.owner, mesh, device_id=node)

        resp = self.client.post(
            "/devices", {"node_id": 6, "mesh_id": mesh["id"], "is_gateway": False}, format="json",
            **self.auth_headers(self.owner),
        )

        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.json()["limit"], "active_devices")

    @LIMITED
    def test_a_superuser_can_add_beyond_an_owners_limit(self):
        mesh = self.new_mesh().json()
        for node in range(1, 6):
            self.create_node(self.owner, mesh, device_id=node)

        resp = self.client.post(
            "/devices", {"node_id": 6, "mesh_id": mesh["id"], "is_gateway": False}, format="json",
            **self.auth_headers(self.admin),
        )

        self.assertEqual(resp.status_code, 201, resp.content)

    @LIMITED
    def test_devices_not_heard_for_the_active_period_stop_counting(self):
        mesh = self.new_mesh().json()
        for node in range(1, 6):
            self.create_node(self.owner, mesh, device_id=node)
        long_ago = timezone.now() - timedelta(days=31)
        Device.objects.filter(mesh_id=mesh["id"], device_id=1).update(last_seen=long_ago, created_at=long_ago)

        self.assertTrue(plans.has_room(self.owner_row(), "active_devices"))
        self.assertEqual(plans.usage(self.owner_row(), "active_devices"), 4)

    @LIMITED
    def test_allowing_a_rejected_device_counts_against_the_limit(self):
        mesh = self.new_mesh().json()
        for node in range(1, 6):
            self.create_node(self.owner, mesh, device_id=node)
        rejected = Device.objects.create(mesh_id=mesh["id"], device_id=7, is_allowed=False)

        resp = self.client.put(f"/devices/{rejected.id}", {"is_allowed": True}, format="json", **self.auth_headers(self.owner))

        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.json()["limit"], "active_devices")

    @LIMITED
    def test_free_allows_no_sources_or_sinks(self):
        owner = self.owner_row()
        for kind in ("sources", "sinks"):
            with self.assertRaises(plans.PlanLimitReached):
                plans.check(owner, kind)


class PlanGrantTests(PlanTestCase):
    def grant(self, body, by=None):
        return self.client.put(f"/owners/{self.owner['id']}/plan", body, format="json", **self.auth_headers(by or self.admin))

    @LIMITED
    def test_a_granted_plan_raises_the_limits(self):
        self.assertEqual(self.grant({"plan": "medium", "note": "Community network"}).status_code, 200)

        self.assertEqual(self.new_mesh(channel_id="A").status_code, 201)
        self.assertEqual(self.new_mesh(channel_id="B").status_code, 201)
        body = self.client.get("/owners/me/plan", **self.auth_headers(self.owner)).json()
        self.assertEqual(body["plan"]["code"], "medium")
        self.assertEqual(body["limits"], {"meshes": 3, "active_devices": 50, "sources": 1, "sinks": 2})
        self.assertEqual(body["usage"]["meshes"], 2)
        self.assertEqual((body["granted"], body["note"], body["limits_enabled"]), (True, "Community network", True))

    @LIMITED
    def test_a_grant_can_override_one_limit(self):
        self.grant({"plan": "free", "max_meshes": 2})

        self.assertEqual(self.new_mesh(channel_id="A").status_code, 201)
        self.assertEqual(self.new_mesh(channel_id="B").status_code, 201)
        self.assertEqual(self.new_mesh(channel_id="C").status_code, 403)
        self.assertEqual(plans.limits_for(self.owner_row())["active_devices"], 5)

    @LIMITED
    def test_revoking_returns_the_account_to_free_and_removes_nothing(self):
        self.grant({"plan": "medium"})
        self.new_mesh(channel_id="A")
        self.new_mesh(channel_id="B")

        self.assertEqual(
            self.client.delete(f"/owners/{self.owner['id']}/plan", **self.auth_headers(self.admin)).status_code, 204
        )

        body = self.client.get("/owners/me/plan", **self.auth_headers(self.owner)).json()
        self.assertEqual((body["plan"]["code"], body["granted"], body["usage"]["meshes"]), ("free", False, 2))
        self.assertEqual(self.new_mesh(channel_id="C").status_code, 403)

    def test_only_superusers_grant_or_revoke(self):
        self.assertEqual(self.grant({"plan": "large"}, by=self.owner).status_code, 403)
        self.assertEqual(
            self.client.delete(f"/owners/{self.owner['id']}/plan", **self.auth_headers(self.owner)).status_code, 403
        )
        self.assertFalse(AccountPlan.objects.exists())

    def test_superusers_are_shown_as_unlimited(self):
        body = self.client.get("/owners/me/plan", **self.auth_headers(self.admin)).json()

        self.assertTrue(body["unlimited"])


class PlanListTests(PlanTestCase):
    def test_everyone_sees_the_public_plans_in_order(self):
        Plan.objects.filter(code="custom").update(is_public=False)

        codes = [p["code"] for p in self.client.get("/plans").json()]

        self.assertEqual(codes, ["free", "medium", "large"])
        admin_codes = [p["code"] for p in self.client.get("/plans", **self.auth_headers(self.admin)).json()]
        self.assertIn("custom", admin_codes)

    @LIMITED
    def test_superusers_edit_a_plan_and_it_applies_at_once(self):
        resp = self.client.patch("/plans/free", {"max_meshes": 2}, format="json", **self.auth_headers(self.admin))

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self.new_mesh(channel_id="A").status_code, 201)
        self.assertEqual(self.new_mesh(channel_id="B").status_code, 201)
        self.assertEqual(
            self.client.patch("/plans/free", {"max_meshes": 9}, format="json", **self.auth_headers(self.owner)).status_code,
            403,
        )


class PlanRequestTests(PlanTestCase):
    def ask(self, plan="medium", reason="A community network in our town"):
        return self.client.post(
            "/owners/me/plan-request", {"plan": plan, "reason": reason}, format="json", **self.auth_headers(self.owner)
        )

    def test_a_request_emails_the_superusers(self):
        resp = self.ask()

        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(resp.json()["status"], "pending")
        self.assertEqual([m.to for m in mail.outbox], [["plan-admin@example.com"]])
        self.assertIn("Medium plan requested", mail.outbox[0].subject)

    def test_one_superusers_failed_email_does_not_stop_the_others(self):
        second = self.create_owner(name="Admin 2", email="plan-admin2@example.com")
        self.promote_to_superuser(second)
        mail.outbox.clear()
        real_send = emailing.send_templated_email

        def first_fails(to_email, *args, **kwargs):
            if to_email == "plan-admin@example.com":
                raise RuntimeError("mail server down")
            return real_send(to_email, *args, **kwargs)

        with patch.object(emailing, "send_templated_email", side_effect=first_fails):
            resp = self.ask()

        self.assertEqual(resp.status_code, 201)
        self.assertEqual([m.to for m in mail.outbox], [["plan-admin2@example.com"]])

    def test_one_pending_request_at_a_time(self):
        self.ask()

        self.assertEqual(self.ask(plan="large").status_code, 409)

    def test_the_current_plan_cannot_be_requested(self):
        self.assertEqual(self.ask(plan="free").status_code, 409)

    def test_a_plan_kept_for_grants_cannot_be_requested(self):
        Plan.objects.filter(code="custom").update(is_public=False)

        self.assertEqual(self.ask(plan="custom").status_code, 400)

    @LIMITED
    def test_approving_grants_the_plan_and_emails_the_owner(self):
        request_id = self.ask().json()["id"]
        mail.outbox.clear()

        resp = self.client.put(
            f"/plan-requests/{request_id}", {"decision": "approve", "note": "Invoice sent"}, format="json",
            **self.auth_headers(self.admin),
        )

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(plans.plan_of(self.owner_row())[0].code, "medium")
        self.assertEqual(AccountPlan.objects.get(owner_id=self.owner["id"]).note, "Invoice sent")
        self.assertEqual([m.to for m in mail.outbox], [["plan-owner@example.com"]])
        self.assertIn("approved", mail.outbox[0].body)
        self.assertEqual(self.new_mesh(channel_id="A").status_code, 201)
        self.assertEqual(self.new_mesh(channel_id="B").status_code, 201)

    def test_rejecting_leaves_the_plan_and_cannot_be_decided_twice(self):
        request_id = self.ask().json()["id"]

        self.client.put(f"/plan-requests/{request_id}", {"decision": "reject"}, format="json", **self.auth_headers(self.admin))

        self.assertEqual(plans.plan_of(self.owner_row())[0].code, "free")
        self.assertEqual(PlanRequest.objects.get(pk=request_id).status, "rejected")
        again = self.client.put(f"/plan-requests/{request_id}", {"decision": "approve"}, format="json", **self.auth_headers(self.admin))
        self.assertEqual(again.status_code, 409)

    def test_only_superusers_list_and_decide(self):
        request_id = self.ask().json()["id"]

        self.assertEqual(self.client.get("/plan-requests", **self.auth_headers(self.owner)).status_code, 403)
        self.assertEqual(
            self.client.put(f"/plan-requests/{request_id}", {"decision": "approve"}, format="json",
                            **self.auth_headers(self.owner)).status_code,
            403,
        )
        listed = self.client.get("/plan-requests", **self.auth_headers(self.admin)).json()
        self.assertEqual([(r["plan"], r["owner_email"]) for r in listed], [("medium", "plan-owner@example.com")])


class HeardOverTheLimitTests(PlanTestCase):
    """Nodes heard on the air past the limit are registered, but rejected, and the owner is told once a day."""

    def setUp(self):
        super().setUp()
        self.mesh = self.new_mesh().json()
        for node in range(1, 6):
            self.create_node(self.owner, self.mesh, device_id=node)
        self.fake_publisher.reset_mock()
        mail.outbox.clear()

    def hear(self, device_id):
        Sightings._upsert({"op": "upsert", "mesh_id": self.mesh["id"], "device_id": device_id})
        return Device.objects.get(mesh_id=self.mesh["id"], device_id=device_id)

    @LIMITED
    def test_a_node_over_the_limit_is_registered_rejected(self):
        device = self.hear(10)

        self.assertFalse(device.is_allowed)
        self.fake_publisher.publish_node_reject.assert_called_once()
        self.assertEqual([m.to for m in mail.outbox], [["plan-owner@example.com"]])
        self.assertIn("not added", mail.outbox[0].subject)

    @LIMITED
    def test_the_owner_is_emailed_once_a_day(self):
        self.hear(10)
        self.hear(11)

        self.assertEqual(len(mail.outbox), 1)

    @LIMITED
    def test_a_node_registered_allowed_meanwhile_is_left_allowed(self):
        # Another writer took the last place between the lookup and the registration.
        Device.objects.create(mesh_id=self.mesh["id"], device_id=10, is_allowed=True)

        device = Sightings._register(Device.objects.get(mesh_id=self.mesh["id"], device_id=1).mesh, 10)

        self.assertTrue(device.is_allowed)
        self.fake_publisher.publish_node_reject.assert_not_called()

    def test_without_limits_every_node_is_allowed(self):
        self.assertTrue(self.hear(10).is_allowed)
        self.fake_publisher.publish_node_reject.assert_not_called()
