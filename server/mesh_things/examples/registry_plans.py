#!/usr/bin/env python3
"""See the plans, your own plan and usage, ask for a higher plan for some months, and start it once approved.

With a superuser's key, also list and decide plan requests, grant or revoke an owner's
plan, with limits of their own where agreed, list the accounts held to a limit, and set a plan's price. Billing is
arranged with the cooperative directly; the API only records the plan.
"""
import argparse
import os
import sys

from mesh_things.client import MeshThings

API_URL = os.environ.get("MESH_THINGS_URL", "http://localhost")


def show_plan(plan: dict) -> None:
    limits, usage = plan["limits"], plan["usage"]
    print(f"Plan: {plan['plan']['name']}" + ("  (unlimited: superuser)" if plan["unlimited"] else ""))
    if not plan["limits_enabled"]:
        print("This instance does not limit accounts.")
    if plan["ends_at"]:
        print(f"Ends on {plan['ends_at'][:10]}, when the account returns to Free")
    if plan["ended_plan"]:
        print(f"Your {plan['ended_plan']['name']} plan ended on {plan['ended_plan']['ended_at'][:10]}")
    if plan["readings_deletion"]:
        print(f"Readings from before {plan['readings_deletion']['data_until'][:10]} are deleted on "
              f"{plan['readings_deletion']['delete_after'][:10]}")
    for kind in ("meshes", "active_devices", "sources", "sinks"):
        limit = "unlimited" if limits[kind] is None else limits[kind]
        print(f"  {kind.replace('_', ' '):15} {usage[kind]} of {limit}")
    for hit in plan["limit_hits"]:
        print(f"Reached the {hit['kind'].replace('_', ' ')} limit {hit['count']} time(s), last on {hit['last_at']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--api-key", default=os.environ.get("MESH_THINGS_API_KEY"))
    parser.add_argument("--list", action="store_true", help="list the plans, their limits and prices")
    parser.add_argument("--request", metavar="PLAN", help="ask for this plan (with --reason and --months)")
    parser.add_argument("--reason", help="what the plan is for, shown to superusers")
    parser.add_argument("--months", type=int, help="how long the plan lasts, 1 to 36; for --request, --approve or --grant")
    parser.add_argument("--start", action="store_true", help="start your approved request; its months count from now")
    parser.add_argument("--requests", action="store_true", help="superusers: list pending plan requests")
    parser.add_argument("--limit-hits", action="store_true", help="superusers: list accounts held to their plan's limits")
    parser.add_argument("--approve", metavar="REQUEST_ID", help="superusers: approve a request")
    parser.add_argument("--reject", metavar="REQUEST_ID", help="superusers: reject a request")
    parser.add_argument("--note", default="", help="note for a decision or a grant, shown to the owner")
    parser.add_argument("--owner-id", help="superusers: the owner to grant a plan to, or revoke it from")
    parser.add_argument("--grant", metavar="PLAN", help="superusers: put --owner-id on this plan")
    parser.add_argument("--max-devices", type=int, help="with --grant, active devices for this owner alone")
    parser.add_argument("--set-price", nargs=2, metavar=("PLAN", "EUROS"), help="superusers: set a plan's monthly price")
    parser.add_argument("--revoke", action="store_true", help="superusers: return --owner-id to Free")
    args = parser.parse_args()
    if not args.api_key:
        sys.exit("Pass --api-key or set MESH_THINGS_API_KEY")
    api = MeshThings(API_URL, args.api_key)

    if args.list:
        for plan in api.plans.list():
            limits = [plan[f"max_{k}"] for k in ("meshes", "active_devices", "sources", "sinks")]
            shown = ["unlimited" if v is None else v for v in limits]
            kept = f"{plan['retention_days']} days" if plan["retention_days"] else "as long as the terms"
            price = f"{plan['monthly_price']} euros a month" if plan["monthly_price"] else "by agreement"
            print(f"{plan['code']:8} {plan['name']:8} {price}, meshes {shown[0]}, devices {shown[1]}, "
                  f"sources {shown[2]}, sinks {shown[3]}, readings kept {kept}")
    elif args.set_price:
        plan = api.plans.partial_update(args.set_price[0], body={"monthly_price": args.set_price[1]})
        print(f"{plan['name']}: {plan['monthly_price']} euros a month")
    elif args.request:
        if not args.reason or not args.months:
            sys.exit("Pass --reason and --months with --request")
        made = api.owners.me_plan_request_create(
            body={"plan": args.request, "reason": args.reason, "months": args.months}
        )
        print(f"Asked for {made['plan_name']} for {made['months']} month(s): {made['status']}")
    elif args.start:
        show_plan(api.owners.me_plan_request_start_create())
    elif args.requests:
        for req in api.plan_requests.list():
            print(f"{req['id']}  {req['owner_email']} wants {req['plan']} for {req['months']} month(s): {req['reason']}")
    elif args.limit_hits:
        for hit in api.plan_limit_hits.list():
            offered = "offered" if hit["offer_sent_at"] else "not offered yet"
            print(f"{hit['owner_email']} on {hit['plan']}: {hit['kind']} x{hit['count']}, last {hit['last_at']} ({offered})")
    elif args.approve or args.reject:
        decided = api.plan_requests.update(
            args.approve or args.reject,
            body={"decision": "approve" if args.approve else "reject", "note": args.note, "months": args.months},
        )
        print(f"{decided['owner_email']}: {decided['plan']} for {decided['months']} month(s) {decided['status']}")
    elif args.grant or args.revoke:
        if not args.owner_id:
            sys.exit("Pass --owner-id with --grant or --revoke")
        if args.revoke:
            api.owners.plan_delete(args.owner_id)
            print("Revoked: the account is on Free")
        else:
            show_plan(api.owners.plan_update(
                args.owner_id,
                body={"plan": args.grant, "max_active_devices": args.max_devices, "note": args.note, "months": args.months},
            ))
    else:
        show_plan(api.owners.me_plan_get())


if __name__ == "__main__":
    main()
