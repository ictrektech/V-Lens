#!/usr/bin/env python3
"""Live end-to-end smoke test for the OCR worker node flow.

It exercises the same admin API the node page uses:

    overview -> deploy -> wait running -> health -> register OCR
    -> select OCR node -> stop -> delete

Requirements (environment):
    V_LENS_BASE_URL       V-Lens URL, e.g. http://127.0.0.1:18080
    V_LENS_ADMIN_TOKEN    VOS user token whose role_code is system_admin
    V_LENS_E2E_NODE_ID    optional target node id; defaults to the first target
    V_LENS_E2E_KIND       optional, ssh (default) or cluster
    V_LENS_E2E_TIMEOUT    optional seconds, default 300
    V_LENS_E2E_KEEP=1     keep the deployment after the test

The script stops early with a diagnostic when the environment itself is not
ready (no worker image, no targets, Scheduler unreachable), so it can be used
before handing over a real admin token.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from typing import Any

import httpx


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _fail(message: str, code: int = 1) -> None:
    print(f"\n[FAIL] {message}", file=sys.stderr)
    raise SystemExit(code)


def _call(
    client: httpx.Client, method: str, path: str, **kwargs: Any
) -> Any:
    try:
        response = client.request(method, path, **kwargs)
    except httpx.HTTPError as exc:
        _fail(f"{method} {path} -> {exc}")
    print(f"  {method:6} {path:48} {response.status_code}")
    if response.status_code >= 400:
        print(response.text)
        _fail(f"{method} {path} rejected with HTTP {response.status_code}")
    if not response.content:
        return {}
    try:
        return response.json()
    except ValueError:
        return {"raw": response.text}


def _find_deployment(overview: dict, deployment_id: str) -> dict | None:
    for row in overview.get("deployments") or []:
        if row.get("id") == deployment_id:
            return row
    return None


def _wait(
    client: httpx.Client,
    deployment_id: str,
    predicate,
    label: str,
    timeout: int,
) -> dict:
    deadline = time.monotonic() + timeout
    last: dict | None = None
    while time.monotonic() < deadline:
        overview = _call(client, "GET", "/api/nodes/overview")
        last = _find_deployment(overview, deployment_id)
        if last and predicate(last):
            return last
        if last and last.get("state") == "failed":
            _fail(f"{label} failed: {last.get('last_error') or 'unknown error'}")
        time.sleep(3)
    _fail(f"{label} timed out; last={last}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default=_env("V_LENS_BASE_URL", "http://127.0.0.1:18080"))
    parser.add_argument("--token", default=_env("V_LENS_ADMIN_TOKEN"))
    parser.add_argument("--node-id", default=_env("V_LENS_E2E_NODE_ID"))
    parser.add_argument("--kind", default=_env("V_LENS_E2E_KIND", "ssh"))
    parser.add_argument("--profile", default=_env("V_LENS_E2E_PROFILE"))
    parser.add_argument("--timeout", type=int, default=int(_env("V_LENS_E2E_TIMEOUT", "300")))
    parser.add_argument("--keep", action="store_true", default=_env("V_LENS_E2E_KEEP") == "1")
    parser.add_argument("--deployment-id", default=_env("V_LENS_E2E_DEPLOYMENT_ID"))
    parser.add_argument(
        "--preflight",
        action="store_true",
        help="only verify admin identity and scheduler inventory; do not deploy",
    )
    args = parser.parse_args()

    if not args.token:
        _fail("V_LENS_ADMIN_TOKEN is required (VOS system_admin user token)")

    headers = {"Authorization": f"Bearer {args.token}"}
    with httpx.Client(base_url=args.base_url.rstrip("/"), headers=headers, timeout=60.0) as client:
        print("== admin identity ==")
        _call(client, "GET", "/api/nodes/me")

        print("\n== scheduler inventory ==")
        overview = _call(client, "GET", "/api/nodes/overview")
        if not overview.get("configured"):
            _fail(
                "node management is not configured: set V_LENS_WORKER_IMAGE "
                "(or V_LENS_WORKER_IMAGES) and check V_SCHEDULER_BASE_URL"
            )
        targets = overview.get("targets") or []
        if not targets:
            _fail("no deployable targets returned by the scheduler")
        target = next(
            (row for row in targets if row.get("node_id") == args.node_id),
            targets[0],
        )
        print(f"  target: {target['name']} ({target['node_id']}, {target['profile']})")
        if args.preflight:
            print(
                f"\n[OK] preflight: {len(targets)} target(s), "
                f"{len(overview.get('deployments') or [])} deployment(s)"
            )
            return

        deployment_id = args.deployment_id
        if not deployment_id:
            print("\n== deploy worker ==")
            receipt = _call(
                client,
                "POST",
                "/api/nodes/deployments",
                json={
                    "kind": args.kind,
                    "node_id": target["node_id"],
                    "profile": args.profile or target["profile"],
                },
            )
            deployment_id = receipt["id"]
            print(f"  deployment: {deployment_id} ({receipt.get('state')})")

        print("\n== wait for running ==")
        running = _wait(
            client,
            deployment_id,
            lambda row: row.get("state") == "running" and bool(row.get("endpoint")),
            "deployment",
            args.timeout,
        )
        print(f"  endpoint: {running.get('endpoint')}")

        print("\n== push OCR weights ==")
        pushed = _call(
            client, "POST", f"/api/nodes/deployments/{deployment_id}/weights"
        )
        print(
            f"  pushed={pushed.get('pushed')} bytes={pushed.get('bytes')} "
            f"reason={pushed.get('reason') or pushed.get('transfer_id')}"
        )

        print("\n== wait for model ready ==")
        deadline = time.monotonic() + args.timeout
        health: dict = {}
        while time.monotonic() < deadline:
            health = _call(client, "GET", f"/api/nodes/deployments/{deployment_id}/health")
            print(f"  model_ready={health.get('model_ready')} state={health.get('provisioning', {}).get('state')}")
            if health.get("model_ready"):
                break
            time.sleep(5)
        if not health.get("model_ready"):
            _fail("worker started but the OCR model never became ready")

        print("\n== register OCR upstream ==")
        registration = _call(
            client, "POST", f"/api/nodes/deployments/{deployment_id}/register"
        )
        print(f"  upstream={registration.get('upstream_name')} model={registration.get('model_id')}")

        print("\n== select OCR node ==")
        options = _call(client, "GET", "/api/nodes/ocr-options")
        model_ids = {row.get("model_id") for row in options.get("options") or []}
        if registration.get("model_id") not in model_ids:
            _fail("registered worker did not appear in OCR node options")
        _call(
            client,
            "PUT",
            "/api/nodes/ocr-selection",
            json={"deployment_id": deployment_id},
        )

        print("\n== stop worker ==")
        _call(client, "POST", f"/api/nodes/deployments/{deployment_id}/stop")
        _wait(
            client,
            deployment_id,
            lambda row: row.get("state") in ("stopped", "stopping"),
            "stop",
            args.timeout,
        )

        if args.keep:
            print(f"\n[OK] kept deployment {deployment_id}")
            return

        print("\n== delete worker ==")
        _call(client, "DELETE", f"/api/nodes/deployments/{deployment_id}")
        print("\n[OK] end-to-end node flow passed")


if __name__ == "__main__":
    main()
