"""Plans hold each account to its limits, owners ask for higher ones for some months, and superusers grant them."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import patch

import redis
from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.core import mail
from django.core.cache import cache
from django.db import OperationalError, connection, transaction
from django.test import override_settings
from django.utils import timezone

from registry import data_lifecycle, emailing, plans
from registry.management.commands.consume_device_sightings import Command as Sightings
from registry.models import AccountPlan, DataDeletion, Device, Plan, PlanLimitHit, PlanRequest
from registry.terms import terms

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

    def revoke(self):
        return self.client.delete(f"/owners/{self.owner['id']}/plan", **self.auth_headers(self.admin))

    def test_a_grant_emails_the_owner_the_plan_its_limits_and_the_note(self):
        self.grant({"plan": "custom", "max_active_devices": 1700, "note": "Community partner"})

        [email] = mail.outbox
        self.assertEqual(email.to, ["plan-owner@example.com"])
        self.assertEqual(email.subject, "You are now on the Custom plan - Mesh Things")
        self.assertIn("Active devices: 1700", email.body)
        self.assertIn("Meshes: Unlimited", email.body)
        self.assertIn("Community partner", email.body)
        self.assertIn("/plan", email.body)
        # Limits are off here, so the email does not say they apply yet.
        self.assertIn("These limits apply once plan limits are switched on", email.body)

    @LIMITED
    def test_a_revocation_emails_the_free_limits_and_when_older_readings_go(self):
        self.new_mesh(channel_id="A")
        self.grant({"plan": "medium"})
        mail.outbox.clear()

        self.revoke()

        [email] = mail.outbox
        deletion = DataDeletion.objects.get()
        self.assertEqual(email.subject, "Your account is back on the Free plan - Mesh Things")
        self.assertIn("Meshes: 1", email.body)
        self.assertIn("Readings kept: 180 days", email.body)
        self.assertIn(f"deleted from your meshes on {deletion.delete_after.date().isoformat()}", email.body)

    @LIMITED
    def test_a_superuser_is_told_plan_limits_do_not_hold_it_on_a_grant_and_a_revocation(self):
        path = f"/owners/{self.admin['id']}/plan"
        self.client.put(path, {"plan": "medium"}, format="json", **self.auth_headers(self.admin))
        self.client.delete(path, **self.auth_headers(self.admin))

        self.assertEqual(len(mail.outbox), 2)
        for email in mail.outbox:
            self.assertIn("it is not held to plan limits", email.body)
            self.assertNotIn("switched on", email.body)

    def test_revoking_an_account_already_on_free_sends_nothing(self):
        self.assertEqual(self.revoke().status_code, 204)

        self.assertEqual(mail.outbox, [])

    def test_a_grant_stands_when_its_email_fails(self):
        with patch("registry.data_lifecycle.send_plan_changed_email", side_effect=RuntimeError("smtp down")):
            self.assertEqual(self.grant({"plan": "medium"}).status_code, 200)

        self.assertEqual(AccountPlan.objects.get(owner_id=self.owner["id"]).plan_id, "medium")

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

    def test_everyone_reads_the_prices_a_superuser_sets(self):
        self.client.patch(
            "/plans/medium", {"monthly_price": "30.50", "yearly_price": None}, format="json", **self.auth_headers(self.admin)
        )

        prices = {p["code"]: (p["monthly_price"], p["yearly_price"]) for p in self.client.get("/plans").json()}
        self.assertEqual(prices["medium"], ("30.50", None))
        self.assertEqual(prices["free"], ("0.00", "0.00"))
        self.assertEqual(prices["custom"], (None, None))


class PlanRequestTests(PlanTestCase):
    def ask(self, plan="medium", reason="A community network in our town", months=6):
        return self.client.post(
            "/owners/me/plan-request", {"plan": plan, "reason": reason, "months": months}, format="json",
            **self.auth_headers(self.owner),
        )

    def approve(self, request_id, **body):
        return self.client.put(
            f"/plan-requests/{request_id}", {"decision": "approve", **body}, format="json", **self.auth_headers(self.admin)
        )

    def start(self):
        return self.client.post("/owners/me/plan-request/start", **self.auth_headers(self.owner))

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

    def test_months_run_from_one_to_thirty_six(self):
        for months in (0, 37, None):
            with self.subTest(months=months):
                resp = self.ask(months=months)
                self.assertEqual(resp.status_code, 400)
                self.assertIn("months", resp.json())

    def test_one_open_request_at_a_time_pending_or_waiting_to_start(self):
        request_id = self.ask().json()["id"]
        self.assertEqual(self.ask(plan="large").status_code, 409)

        self.approve(request_id)
        self.assertEqual(self.ask(plan="large").status_code, 409)

        self.start()
        # A fourth request in a day would be throttled.
        cache.clear()
        self.assertEqual(self.ask(plan="large").status_code, 201)

    def test_the_current_plan_can_only_be_asked_for_again_to_renew_it(self):
        self.assertEqual(self.ask(plan="free").status_code, 409)
        self.client.put(f"/owners/{self.owner['id']}/plan", {"plan": "medium"}, format="json", **self.auth_headers(self.admin))
        self.assertEqual(self.ask().status_code, 409)

        # A plan with an end can be asked for again before it runs out.
        self.client.put(
            f"/owners/{self.owner['id']}/plan", {"plan": "medium", "months": 2}, format="json", **self.auth_headers(self.admin)
        )
        self.assertEqual(self.ask().status_code, 201)

    def test_a_plan_kept_for_grants_cannot_be_requested(self):
        Plan.objects.filter(code="custom").update(is_public=False)

        self.assertEqual(self.ask(plan="custom").status_code, 400)

    @LIMITED
    def test_an_approved_request_waits_for_its_owner_to_start_it(self):
        request_id = self.ask(months=6).json()["id"]
        mail.outbox.clear()

        resp = self.approve(request_id, note="Invoice sent", months=3)

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual((resp.json()["months"], resp.json()["awaiting_start"]), (3, True))
        # Nothing changes until the owner starts it.
        self.assertEqual(plans.plan_of(self.owner_row())[0].code, "free")
        self.assertEqual([m.to for m in mail.outbox], [["plan-owner@example.com"]])
        self.assertIn("for 3 months", mail.outbox[0].body)
        self.assertIn("Start it from your plan page", mail.outbox[0].body)
        mail.outbox.clear()

        before = timezone.now()
        resp = self.start()

        self.assertEqual(resp.status_code, 200, resp.content)
        granted = AccountPlan.objects.get(owner_id=self.owner["id"])
        self.assertEqual((granted.plan_id, granted.note), ("medium", "Invoice sent"))
        self.assertEqual(granted.ends_at.date(), (before + relativedelta(months=3)).date())
        self.assertEqual(resp.json()["ends_at"][:10], granted.ends_at.date().isoformat())
        self.assertIsNotNone(PlanRequest.objects.get(pk=request_id).started_at)
        self.assertEqual(mail.outbox[0].subject, "Your Medium plan has started - Mesh Things")
        self.assertIn(f"It runs until {granted.ends_at.date().isoformat()}", mail.outbox[0].body)
        self.assertEqual(self.new_mesh(channel_id="A").status_code, 201)
        self.assertEqual(self.new_mesh(channel_id="B").status_code, 201)
        # A started plan cannot be started again, nor is there anything else to start.
        self.assertEqual(self.start().status_code, 409)

    @LIMITED
    def test_the_approval_and_the_start_remind_of_blocked_devices(self):
        mesh = self.new_mesh(channel_id="A").json()
        for blocked, reminded in ((False, False), (True, True)):
            with self.subTest(blocked=blocked):
                if blocked:
                    Device.objects.create(mesh_id=mesh["id"], device_id=0x0A, is_allowed=False)
                request_id = self.ask().json()["id"]
                mail.outbox.clear()

                self.approve(request_id)
                self.start()

                self.assertEqual(len(mail.outbox), 2)
                for email in mail.outbox:
                    for body in (email.body, email.alternatives[0][0]):
                        self.assertEqual("You have 1 blocked device" in body, reminded)

    @LIMITED
    def test_a_started_plan_is_shown_as_ended_however_it_stops(self):
        def grant(code):
            self.client.put(
                f"/owners/{self.owner['id']}/plan", {"plan": code}, format="json", **self.auth_headers(self.admin)
            )

        def renew():
            self.approve(self.ask().json()["id"])
            self.start()

        stops = {
            "its months ran out": (lambda: data_lifecycle.expire_plans(timezone.now() + timedelta(days=200)), "free"),
            "revoked": (
                lambda: self.client.delete(f"/owners/{self.owner['id']}/plan", **self.auth_headers(self.admin)), "free"
            ),
            "replaced by a grant": (lambda: grant("large"), "large"),
            "replaced by a grant of Free": (lambda: grant("free"), "free"),
            "renewed": (renew, "medium"),
        }
        mesh = self.new_mesh().json()
        for name, (stop, plan_after) in stops.items():
            with self.subTest(name):
                cache.clear()
                PlanRequest.objects.all().delete()
                request_id = self.ask().json()["id"]
                self.approve(request_id)
                started = self.start().json()
                self.assertIsNone(PlanRequest.objects.get(pk=request_id).ended_at)
                self.assertEqual((started["ended_plan"], started["readings_deletion"]), (None, None))

                stop()

                self.assertIsNotNone(PlanRequest.objects.get(pk=request_id).ended_at)
                now_on = self.client.get("/owners/me/plan", **self.auth_headers(self.owner)).json()
                self.assertEqual(now_on["plan"]["code"], plan_after)
                if plan_after == "free":
                    self.assertEqual(now_on["ended_plan"]["name"], "Medium")
                    deletion = DataDeletion.objects.get(mesh_id=mesh["id"], status="pending")
                    self.assertEqual(now_on["readings_deletion"]["delete_after"][:19], deletion.delete_after.isoformat()[:19])
                else:
                    self.assertEqual((now_on["ended_plan"], now_on["readings_deletion"]), (None, None))

    def test_only_an_approved_request_can_be_started(self):
        self.assertEqual(self.start().status_code, 409)
        request_id = self.ask().json()["id"]
        self.assertEqual(self.start().status_code, 409)
        self.client.put(f"/plan-requests/{request_id}", {"decision": "reject"}, format="json", **self.auth_headers(self.admin))
        self.assertEqual(self.start().status_code, 409)
        self.assertEqual(plans.plan_of(self.owner_row())[0].code, "free")

    def test_rejecting_leaves_the_plan_and_cannot_be_decided_twice(self):
        request_id = self.ask().json()["id"]

        self.client.put(f"/plan-requests/{request_id}", {"decision": "reject"}, format="json", **self.auth_headers(self.admin))

        self.assertEqual(plans.plan_of(self.owner_row())[0].code, "free")
        self.assertEqual(PlanRequest.objects.get(pk=request_id).status, "rejected")
        again = self.client.put(f"/plan-requests/{request_id}", {"decision": "approve"}, format="json", **self.auth_headers(self.admin))
        self.assertEqual(again.status_code, 409)

    def test_an_approval_can_be_withdrawn_until_the_plan_is_started(self):
        def reject(request_id):
            return self.client.put(
                f"/plan-requests/{request_id}", {"decision": "reject"}, format="json", **self.auth_headers(self.admin)
            )

        withdrawn = self.ask().json()["id"]
        self.approve(withdrawn)
        self.assertEqual(reject(withdrawn).status_code, 200)
        self.assertEqual(self.start().status_code, 409)

        started = self.ask().json()["id"]
        self.approve(started)
        self.start()
        self.assertEqual(reject(started).status_code, 409)
        self.assertEqual(plans.plan_of(self.owner_row())[0].code, "medium")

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
        # The first time, the offer of a higher plan is the email.
        self.assertEqual([m.to for m in mail.outbox], [["plan-owner@example.com"]])
        self.assertIn("device limit", mail.outbox[0].subject)

    @LIMITED
    def test_the_owner_is_emailed_once_a_day(self):
        self.hear(10)
        self.hear(11)

        self.assertEqual(len(mail.outbox), 1)

    @LIMITED
    def test_after_the_offer_a_later_day_brings_the_device_notice(self):
        self.hear(10)
        cache.delete(plans.DEVICE_NOTICE_KEY.format(owner_id=self.owner["id"]))

        self.hear(11)

        self.assertEqual(len(mail.outbox), 2)
        self.assertIn("not added", mail.outbox[1].subject)
        self.assertEqual(PlanLimitHit.objects.get().count, 2)

    @LIMITED
    def test_an_offer_from_a_refused_create_also_holds_back_that_days_device_notice(self):
        resp = self.client.post(
            "/devices", {"node_id": 20, "mesh_id": self.mesh["id"], "is_gateway": False}, format="json",
            **self.auth_headers(self.owner),
        )
        self.assertEqual(resp.status_code, 403)

        self.hear(10)

        self.assertEqual([m.subject for m in mail.outbox], ["You reached your device limit - Mesh Things"])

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


class PlanRetentionTests(PlanTestCase):
    """Free keeps six months of readings, deleted daily; the other plans keep them as long as the terms do."""

    def setUp(self):
        super().setUp()
        self.free_mesh = self.new_mesh(channel_id="A").json()
        self.paying = self.create_owner(name="Paying", email="plan-paying@example.com")
        # Not through the API, which locks the plans until the test's transaction ends.
        AccountPlan.objects.create(owner_id=self.paying["id"], plan_id="medium")
        self.paying_mesh = self.new_mesh(owner=self.paying, channel_id="A").json()
        self.admin_mesh = self.new_mesh(owner=self.admin, channel_id="A").json()
        self.fake_store.delete_mesh_readings.reset_mock()

    def trimmed(self):
        return {c.args[0]: c.args[1] for c in self.fake_store.delete_mesh_readings.call_args_list}

    def test_free_is_seeded_with_six_months_and_the_others_with_none(self):
        retention = dict(Plan.objects.values_list("code", "retention_days"))
        self.assertEqual(retention, {"free": 180, "medium": None, "large": None, "custom": None})

    @LIMITED
    def test_only_free_meshes_lose_readings_older_than_six_months(self):
        now = timezone.now()

        self.assertEqual(data_lifecycle.enforce_plan_retention(now), 1)

        cutoff = (now - timedelta(days=180)).replace(minute=0, second=0, microsecond=0)
        # Whole hours, so the archive keeps every reading still inside the six months.
        self.assertEqual(self.trimmed(), {self.free_mesh["id"]: cutoff})

    def revoke(self, owner):
        self.client.delete(f"/owners/{owner['id']}/plan", **self.auth_headers(self.admin))

    def grant(self, owner, code):
        self.client.put(f"/owners/{owner['id']}/plan", {"plan": code}, format="json", **self.auth_headers(self.admin))

    @LIMITED
    def test_moving_to_free_schedules_the_older_readings_for_deletion_after_the_grace_period(self):
        before = timezone.now()
        self.revoke(self.paying)

        deletion = DataDeletion.objects.get(mesh_id=self.paying_mesh["id"])
        grace = timedelta(days=settings.DATA_DELETION_GRACE_DAYS)
        self.assertEqual((deletion.reason, deletion.status), ("plan_retention", "pending"))
        self.assertGreaterEqual(deletion.delete_after, before + grace)
        self.assertEqual(deletion.data_until, data_lifecycle.retention_cutoff(deletion.delete_after, 180))
        # In its grace period the daily pass leaves the mesh alone.
        data_lifecycle.enforce_plan_retention(timezone.now())
        self.assertEqual(set(self.trimmed()), {self.free_mesh["id"]})

    @LIMITED
    def test_the_scheduled_deletion_removes_what_free_does_not_keep_then_the_daily_pass_takes_over(self):
        self.revoke(self.paying)
        deletion = DataDeletion.objects.get(mesh_id=self.paying_mesh["id"])

        data_lifecycle.purge_due_deletions(deletion.delete_after)

        self.assertEqual(self.trimmed(), {self.paying_mesh["id"]: deletion.data_until})
        cache.delete(data_lifecycle.PLAN_RETENTION_KEY)
        self.fake_store.delete_mesh_readings.reset_mock()
        data_lifecycle.enforce_plan_retention(deletion.delete_after)
        self.assertEqual(set(self.trimmed()), {self.free_mesh["id"], self.paying_mesh["id"]})

    @LIMITED
    def test_revoking_again_keeps_the_pending_deletion_and_its_grace_period(self):
        self.revoke(self.paying)
        first = DataDeletion.objects.get(mesh_id=self.paying_mesh["id"])

        self.revoke(self.paying)
        self.grant(self.paying, "free")

        self.assertEqual(list(DataDeletion.objects.values_list("id", "status")), [(first.id, "pending")])

    @LIMITED
    def test_a_downgrade_deletion_brought_forward_deletes_only_what_the_plan_drops_today(self):
        self.revoke(self.paying)
        deletion = DataDeletion.objects.get(mesh_id=self.paying_mesh["id"])

        resp = self.client.post(f"/data-deletions/{deletion.id}/run", **self.auth_headers(self.admin))

        self.assertEqual(resp.status_code, 202, resp.content)
        deletion.refresh_from_db()
        self.assertEqual(deletion.data_until, data_lifecycle.retention_cutoff(deletion.delete_after, 180))
        self.assertEqual(data_lifecycle.purge_due_deletions(timezone.now()), 1)
        deletion.refresh_from_db()
        self.assertEqual(deletion.status, "done")
        self.assertEqual(self.trimmed(), {self.paying_mesh["id"]: deletion.data_until})

    @LIMITED
    def test_a_plan_change_whose_deletions_cannot_be_scheduled_is_rolled_back(self):
        with patch("registry.data_lifecycle.reschedule_plan_retention", side_effect=RuntimeError("database gone")):
            with self.assertRaises(RuntimeError):
                self.revoke(self.paying)

        self.assertEqual(AccountPlan.objects.get(owner_id=self.paying["id"]).plan_id, "medium")

    @LIMITED
    def test_a_downgrade_deletion_is_cancelled_if_the_plan_keeps_the_readings_when_it_is_due(self):
        self.revoke(self.paying)
        deletion = DataDeletion.objects.get(mesh_id=self.paying_mesh["id"])
        # As if a grant had raced the scheduling and left the deletion pending.
        AccountPlan.objects.create(owner_id=self.paying["id"], plan_id="medium")

        data_lifecycle.purge_due_deletions(deletion.delete_after)

        deletion.refresh_from_db()
        self.assertEqual(deletion.status, "cancelled")
        self.fake_store.delete_mesh_readings.assert_not_called()

    @LIMITED
    def test_a_done_downgrade_deletion_is_repeated_only_while_the_plan_drops_the_readings(self):
        self.revoke(self.paying)
        deletion = DataDeletion.objects.get(mesh_id=self.paying_mesh["id"])
        data_lifecycle.purge_due_deletions(deletion.delete_after)
        self.fake_store.delete_mesh_readings.reset_mock()

        self.assertEqual(data_lifecycle.recheck_done_deletions(timezone.now()), 1)
        self.assertEqual(self.trimmed(), {self.paying_mesh["id"]: deletion.data_until})

        self.fake_store.delete_mesh_readings.reset_mock()
        self.grant(self.paying, "medium")
        self.assertEqual(data_lifecycle.recheck_done_deletions(timezone.now()), 0)

        # A later downgrade gives the readings a grace period of their own.
        self.revoke(self.paying)
        self.assertEqual(data_lifecycle.recheck_done_deletions(timezone.now()), 0)
        self.fake_store.delete_mesh_readings.assert_not_called()

    def locked_plans(self) -> set[str]:
        """The plans another connection cannot lock now, as an edit would."""

        def locked(code):
            try:
                with transaction.atomic():
                    Plan.objects.select_for_update(nowait=True).get(pk=code)
                return False
            except OperationalError:
                return True

        def try_each():
            try:
                return {code for code in Plan.objects.values_list("code", flat=True) if locked(code)}
            finally:
                connection.close()

        with ThreadPoolExecutor(1) as pool:
            return pool.submit(try_each).result()

    @LIMITED
    def test_a_plan_cannot_be_edited_while_a_downgrade_deletion_runs(self):
        granted = AccountPlan.objects.get(owner_id=self.paying["id"])
        owner = granted.owner
        granted.delete()
        data_lifecycle.reschedule_plan_retention(owner, None, 180)
        deletion = DataDeletion.objects.get(mesh_id=self.paying_mesh["id"])

        seen = [self.locked_plans()]
        self.fake_store.delete_mesh_readings.side_effect = lambda *args: seen.append(self.locked_plans())
        data_lifecycle.purge_due_deletions(deletion.delete_after)

        self.assertEqual(seen, [set(), {"free"}])

    @LIMITED
    def test_no_plan_can_be_edited_while_another_plan_change_schedules_its_deletions(self):
        changes = {
            "grant": lambda: self.grant(self.paying, "large"),
            "edit": lambda: self.client.patch(
                "/plans/medium", {"retention_days": 365}, format="json", **self.auth_headers(self.admin)
            ),
            "revocation": lambda: self.revoke(self.paying),
        }
        for name, change in changes.items():
            seen = [self.locked_plans()]
            with self.subTest(change=name), patch(
                "registry.data_lifecycle.reschedule_plan_retention",
                side_effect=lambda *args: seen.append(self.locked_plans()) or 0,
            ):
                with transaction.atomic():
                    change()
                    # Undone, so the next change starts with no plan locked.
                    transaction.set_rollback(True)
                self.assertEqual(seen, [set(), {"free", "medium", "large", "custom"}])

    @LIMITED
    def test_the_trim_uses_the_plans_retention_as_it_is_when_it_deletes(self):
        free = Plan.objects.get(code="free")
        Plan.objects.filter(code="free").update(retention_days=365)
        now = timezone.now()

        data_lifecycle._trim_mesh(self.fake_store, self.free_mesh["id"], self.owner["id"], free, now)

        self.assertEqual(self.trimmed(), {self.free_mesh["id"]: data_lifecycle.retention_cutoff(now, 365)})

    @LIMITED
    def test_moving_back_up_in_the_grace_period_cancels_the_deletion(self):
        self.revoke(self.paying)
        self.grant(self.paying, "large")

        self.assertEqual(DataDeletion.objects.get(mesh_id=self.paying_mesh["id"]).status, "cancelled")

    @LIMITED
    def test_a_plan_that_keeps_more_but_not_every_reading_keeps_the_grace_period(self):
        Plan.objects.filter(code="large").update(retention_days=365)
        self.revoke(self.paying)
        scheduled = DataDeletion.objects.get(mesh_id=self.paying_mesh["id"])

        self.grant(self.paying, "large")

        [deletion] = DataDeletion.objects.filter(mesh_id=self.paying_mesh["id"])
        self.assertEqual((deletion.status, deletion.delete_after), ("pending", scheduled.delete_after))
        data_lifecycle.enforce_plan_retention(timezone.now())
        self.assertNotIn(self.paying_mesh["id"], self.trimmed())
        data_lifecycle.purge_due_deletions(deletion.delete_after)
        self.assertEqual(
            self.trimmed()[self.paying_mesh["id"]], data_lifecycle.retention_cutoff(deletion.delete_after, 365)
        )

    @LIMITED
    def test_shortening_a_plans_retention_schedules_its_accounts_deletions(self):
        resp = self.client.patch("/plans/medium", {"retention_days": 365}, format="json", **self.auth_headers(self.admin))
        self.assertEqual(resp.status_code, 200)

        deletion = DataDeletion.objects.get(mesh_id=self.paying_mesh["id"])
        self.assertEqual(deletion.reason, "plan_retention")
        self.assertFalse(DataDeletion.objects.filter(mesh_id=self.free_mesh["id"]).exists())

        self.client.patch("/plans/medium", {"retention_days": None}, format="json", **self.auth_headers(self.admin))
        deletion.refresh_from_db()
        self.assertEqual(deletion.status, "cancelled")

    def test_nothing_is_scheduled_while_plans_are_not_enforced(self):
        self.revoke(self.paying)

        self.assertFalse(DataDeletion.objects.exists())

    @LIMITED
    def test_it_runs_once_a_day_and_again_after_a_failure(self):
        self.fake_store.delete_mesh_readings.side_effect = [RuntimeError("influx down"), None, None]
        now = timezone.now()

        self.assertEqual(data_lifecycle.enforce_plan_retention(now), 0)
        self.assertEqual(data_lifecycle.enforce_plan_retention(now), 1)
        self.assertEqual(data_lifecycle.enforce_plan_retention(now), 0)

        self.assertEqual(self.fake_store.delete_mesh_readings.call_count, 2)

    @LIMITED
    def test_a_mesh_whose_owner_left_the_plan_since_it_was_picked_is_not_trimmed(self):
        from registry.models import Owner

        # As if a grant committed between picking the meshes and deleting their readings.
        with patch.object(plans, "owners_on", return_value=Owner.objects.filter(is_superuser=False)):
            trimmed = data_lifecycle.enforce_plan_retention(timezone.now())

        self.assertEqual(trimmed, 1)
        self.assertEqual(set(self.trimmed()), {self.free_mesh["id"]})

    @LIMITED
    def test_a_pass_that_breaks_off_is_tried_again_on_the_next_run(self):
        with patch.object(plans, "owners_on", side_effect=RuntimeError("database gone")):
            with self.assertRaises(RuntimeError):
                data_lifecycle.enforce_plan_retention(timezone.now())

        self.assertEqual(data_lifecycle.enforce_plan_retention(timezone.now()), 1)

    def test_values_that_cannot_be_computed_or_stored_are_refused(self):
        limits = ("max_meshes", "max_active_devices", "max_sources", "max_sinks")
        cases = [(self.client.patch, "/plans/free", {"retention_days": 1_000_000})]
        cases += [(self.client.patch, "/plans/free", {limit: 2**31}) for limit in limits]
        cases += [(self.client.patch, "/plans/free", {"monthly_price": price}) for price in ("-1", "1000000", "1.999")]
        grant = f"/owners/{self.paying['id']}/plan"
        cases += [(self.client.put, grant, {"plan": "medium", limit: 2**31}) for limit in limits]
        for send, path, body in cases:
            with self.subTest(path=path, body=body):
                self.assertEqual(send(path, body, format="json", **self.auth_headers(self.admin)).status_code, 400)

    def test_nothing_is_trimmed_while_plans_are_not_enforced(self):
        self.assertEqual(data_lifecycle.enforce_plan_retention(timezone.now()), 0)

        self.fake_store.delete_mesh_readings.assert_not_called()

    @LIMITED
    def test_the_mesh_and_source_terms_say_how_long_free_keeps_readings(self):
        for kind in ("mesh", "source"):
            footnote = terms(kind, "en")["footnote"]
            self.assertIn("On the Free plan, readings older than 180 days are deleted every day", footnote)
            self.assertIn("Con el plan Free, las lecturas de más de 180 días", terms(kind, "es")["footnote"])
        self.assertNotIn("Free plan", terms("sink", "en")["footnote"])

    def test_the_terms_leave_plans_out_while_they_are_not_enforced(self):
        self.assertNotIn("Free plan", terms("mesh", "en")["footnote"])


class LimitHitTests(PlanTestCase):
    """Each limit an account is held to is recorded, and the first time brings an offer of a higher plan."""

    def offers(self):
        return [m for m in mail.outbox if m.subject.startswith("You reached your")]

    def grant(self, owner, code):
        self.client.put(f"/owners/{owner['id']}/plan", {"plan": code}, format="json", **self.auth_headers(self.admin))

    @LIMITED
    def test_a_refused_create_is_recorded_and_offers_a_higher_plan_once(self):
        self.new_mesh(channel_id="A")

        self.assertEqual(self.new_mesh(channel_id="B").status_code, 403)
        self.assertEqual(self.new_mesh(channel_id="C").status_code, 403)

        hit = PlanLimitHit.objects.get()
        self.assertEqual((hit.kind, hit.plan_id, hit.count), ("meshes", "free", 2))
        self.assertIsNotNone(hit.offer_sent_at)
        [offer] = self.offers()
        self.assertEqual(offer.to, ["plan-owner@example.com"])
        self.assertEqual(offer.subject, "You reached your mesh limit - Mesh Things")
        self.assertIn("allows 1 meshes", offer.body)
        self.assertIn("/plan/request", offer.body)

    @LIMITED
    def test_the_same_limit_on_a_new_plan_brings_a_new_offer(self):
        self.new_mesh(channel_id="A")
        self.new_mesh(channel_id="B")
        self.grant(self.owner, "medium")
        self.new_mesh(channel_id="C")
        self.new_mesh(channel_id="D")

        self.assertEqual(self.new_mesh(channel_id="E").status_code, 403)

        self.assertEqual(sorted(PlanLimitHit.objects.values_list("plan_id", flat=True)), ["free", "medium"])
        self.assertEqual(len(self.offers()), 2)

    @LIMITED
    def test_a_failed_offer_is_sent_on_the_next_hit(self):
        self.new_mesh(channel_id="A")
        with patch.object(emailing, "send_plan_limit_offer_email", side_effect=RuntimeError("smtp down")):
            self.assertEqual(self.new_mesh(channel_id="B").status_code, 403)
        self.assertIsNone(PlanLimitHit.objects.get().offer_sent_at)

        self.new_mesh(channel_id="C")

        self.assertEqual(len(self.offers()), 1)
        self.assertIsNotNone(PlanLimitHit.objects.get().offer_sent_at)

    @LIMITED
    def test_an_offer_the_mail_server_took_stands_when_its_health_record_fails(self):
        self.new_mesh(channel_id="A")
        with patch.object(emailing.email_health, "record_sent", side_effect=redis.RedisError("redis down")):
            self.assertEqual(self.new_mesh(channel_id="B").status_code, 403)

        self.new_mesh(channel_id="C")

        self.assertEqual(len(self.offers()), 1)
        self.assertIsNotNone(PlanLimitHit.objects.get().offer_sent_at)

    @LIMITED
    def test_a_slower_hit_does_not_move_last_at_back(self):
        self.new_mesh(channel_id="A")
        self.new_mesh(channel_id="B")
        latest = PlanLimitHit.objects.get().last_at
        owner = self.owner_row()

        with patch("registry.plans.timezone.now", return_value=latest - timedelta(minutes=5)):
            plans.record_limit_hit(owner, "meshes")

        hit = PlanLimitHit.objects.get()
        self.assertEqual((hit.count, hit.last_at), (2, latest))

    @LIMITED
    def test_nothing_is_recorded_for_superusers(self):
        self.new_mesh(owner=self.admin, channel_id="A")
        self.new_mesh(owner=self.admin, channel_id="B")

        self.assertFalse(PlanLimitHit.objects.exists())

    def test_nothing_is_recorded_while_limits_are_off(self):
        self.new_mesh(channel_id="A")
        self.new_mesh(channel_id="B")

        self.assertFalse(PlanLimitHit.objects.exists())

    @LIMITED
    def test_the_owners_plan_lists_the_limits_of_the_current_plan_reached(self):
        self.new_mesh(channel_id="A")
        self.new_mesh(channel_id="B")

        body = self.client.get("/owners/me/plan", **self.auth_headers(self.owner)).json()
        [hit] = body["limit_hits"]
        self.assertEqual((hit["kind"], hit["count"]), ("meshes", 1))
        self.assertIsNotNone(hit["offer_sent_at"])

        self.grant(self.owner, "medium")
        body = self.client.get("/owners/me/plan", **self.auth_headers(self.owner)).json()
        self.assertEqual(body["limit_hits"], [])

    @LIMITED
    def test_superusers_list_the_accounts_at_their_current_plans_limits(self):
        other = self.create_owner(name="Other", email="plan-other@example.com")
        for owner in (self.owner, other):
            self.new_mesh(owner=owner, channel_id="A")
            self.new_mesh(owner=owner, channel_id="B")
        self.grant(other, "medium")

        current = self.client.get("/plan-limit-hits", **self.auth_headers(self.admin)).json()
        every = self.client.get("/plan-limit-hits?current=false", **self.auth_headers(self.admin)).json()

        self.assertEqual(
            [(h["owner_email"], h["plan"], h["kind"]) for h in current], [("plan-owner@example.com", "free", "meshes")]
        )
        self.assertEqual(len(every), 2)
        self.assertEqual(self.client.get("/plan-limit-hits?kind=devices", **self.auth_headers(self.admin)).status_code, 400)
        self.assertEqual(self.client.get("/plan-limit-hits", **self.auth_headers(self.owner)).status_code, 403)


class PlanEndTests(PlanTestCase):
    def grant(self, months=None, plan="medium"):
        body = {"plan": plan, **({"months": months} if months else {})}
        return self.client.put(f"/owners/{self.owner['id']}/plan", body, format="json", **self.auth_headers(self.admin))

    def granted(self):
        return AccountPlan.objects.filter(owner_id=self.owner["id"]).first()

    def test_a_grant_without_months_has_no_end(self):
        self.grant()

        self.assertIsNone(self.granted().ends_at)
        self.assertEqual(data_lifecycle.expire_plans(timezone.now() + timedelta(days=3650)), 0)

    def test_the_owner_is_told_once_before_the_end(self):
        self.grant(months=1)
        ends_at = self.granted().ends_at
        mail.outbox.clear()

        self.assertEqual(data_lifecycle.send_plan_end_notices(ends_at - timedelta(days=settings.PLAN_END_NOTICE_DAYS + 1)), 0)
        self.assertEqual(data_lifecycle.send_plan_end_notices(ends_at - timedelta(days=10)), 1)
        self.assertEqual(data_lifecycle.send_plan_end_notices(ends_at - timedelta(days=9)), 0)

        [email] = mail.outbox
        self.assertEqual(email.subject, f"Your Medium plan ends on {ends_at.date().isoformat()} - Mesh Things")
        # Limits are off here, so Free's limits and retention are not promised.
        self.assertNotIn("refused", email.body)

    @LIMITED
    def test_the_notice_names_the_free_limits_while_plans_are_enforced(self):
        self.grant(months=1)
        mail.outbox.clear()

        data_lifecycle.send_plan_end_notices(self.granted().ends_at - timedelta(days=10))

        self.assertIn("beyond the Free limits are refused", mail.outbox[0].body)

    def test_the_notice_says_how_to_keep_the_plan(self):
        Plan.objects.filter(code="custom").update(is_public=False)
        for plan, how in (("medium", "request it again"), ("custom", "contact the administrators")):
            with self.subTest(plan):
                self.grant(months=1, plan=plan)
                mail.outbox.clear()

                data_lifecycle.send_plan_end_notices(self.granted().ends_at - timedelta(days=10))

                [email] = mail.outbox
                self.assertIn(how, email.body)
                self.assertIn(how, email.alternatives[0][0])

    def test_a_grant_replacing_the_one_being_noticed_keeps_its_own_notice(self):
        self.grant(months=1)
        ends_at = self.granted().ends_at

        def regrant_meanwhile(*args):
            self.grant(months=1, plan="large")

        with patch("registry.data_lifecycle.send_plan_ending_email", side_effect=regrant_meanwhile):
            data_lifecycle.send_plan_end_notices(ends_at - timedelta(days=10))

        self.assertEqual(self.granted().plan_id, "large")
        self.assertIsNone(self.granted().end_notice_sent_at)

    @LIMITED
    def test_an_ended_plan_returns_the_account_to_free_as_a_revocation_does(self):
        mesh = self.new_mesh().json()
        self.grant(months=1)
        ends_at = self.granted().ends_at
        mail.outbox.clear()

        self.assertEqual(data_lifecycle.expire_plans(ends_at - timedelta(seconds=1)), 0)
        self.assertEqual(data_lifecycle.expire_plans(ends_at), 1)

        self.assertIsNone(self.granted())
        [email] = mail.outbox
        self.assertEqual(email.subject, "Your Medium plan has ended - Mesh Things")
        self.assertIn("back on the Free plan", email.body)
        # Free keeps less than Medium, so the older readings are scheduled as after a revocation.
        self.assertTrue(DataDeletion.objects.filter(mesh_id=mesh["id"], status="pending").exists())

    def test_a_plan_granted_again_before_the_end_is_kept(self):
        self.grant(months=1)
        ends_at = self.granted().ends_at
        self.grant()

        self.assertEqual(data_lifecycle.expire_plans(ends_at + timedelta(days=1)), 0)
        self.assertEqual(self.granted().plan_id, "medium")
