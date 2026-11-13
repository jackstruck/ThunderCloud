"""Start the gated Telegram VM for a backfill pass or weekly scan."""

from __future__ import annotations

import argparse
import json
import os
import time

import google.auth
from google.auth.transport.requests import AuthorizedSession


def endpoint(project: str, zone: str, name: str) -> str:
    return f"https://compute.googleapis.com/compute/v1/projects/{project}/zones/{zone}/instances/{name}"


def request_json(session, method: str, url: str, **kwargs):
    response = session.request(method,url,timeout=30,**kwargs)
    response.raise_for_status()
    return response.json()


def wait_metadata(session, url: str, expected: dict[str, str]) -> None:
    for _ in range(60):
        instance = request_json(session,"GET",url)
        items = {item["key"]:item["value"] for item in instance.get("metadata",{}).get("items",[])}
        if all(items.get(key) == value for key,value in expected.items()):
            return
        time.sleep(2)
    raise TimeoutError("Telegram VM run mode update did not become visible")


def start(mode: str, pilot_ids: list[int] | None = None) -> dict:
    if mode not in {"inventory","pilot","backfill","weekly","status"}:
        raise ValueError("Unknown Telegram VM mode")
    if mode == "pilot":
        if not pilot_ids or len(pilot_ids) > 50 or len(set(pilot_ids)) != len(pilot_ids) or any(
                value <= 0 for value in pilot_ids):
            raise ValueError("Pilot requires 1-50 distinct positive message IDs")
    elif pilot_ids is not None:
        raise ValueError("Message IDs are only accepted for pilot mode")
    project = os.environ["FACE_PROJECT_ID"]
    zone = os.environ["FACE_TELEGRAM_ZONE"]
    name = os.environ["FACE_TELEGRAM_VM"]
    credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    session = AuthorizedSession(credentials)
    url = endpoint(project,zone,name)
    instance = request_json(session,"GET",url)
    if instance["status"] != "TERMINATED":
        return {"state":instance["status"],"action":"already_active"}
    metadata = instance.get("metadata",{})
    items = {item["key"]: item["value"] for item in metadata.get("items",[])}
    if items.get("telegram-run-enabled") != "true" and mode != "status":
        return {"state":"gated","action":"skipped"}
    items["telegram-run-mode"] = mode
    if mode == "pilot":
        items["telegram-pilot-message-ids"] = ",".join(str(value) for value in pilot_ids)
    request_json(session,"POST",url+"/setMetadata",json={
        "fingerprint":metadata["fingerprint"],
        "items":[{"key":key,"value":value} for key,value in sorted(items.items())]})
    wait_metadata(session,url,{"telegram-run-mode":mode,
                               **({"telegram-pilot-message-ids":items["telegram-pilot-message-ids"]}
                                  if mode == "pilot" else {})})
    request_json(session,"POST",url+"/start")
    return {"state":"STARTING","action":"started","mode":mode}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode",choices=("backfill","weekly"))
    args = parser.parse_args()
    print(json.dumps(start(args.mode),sort_keys=True))


if __name__ == "__main__":
    main()
