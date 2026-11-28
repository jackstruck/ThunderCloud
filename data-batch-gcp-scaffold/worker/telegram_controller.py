"""Start the gated Telegram VM for a backfill pass or weekly scan."""

from __future__ import annotations

import argparse
import datetime
import json
import os
import time

import google.auth
from google.auth.transport.requests import AuthorizedSession

from .db import Database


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


def wait_operation(session, zone: str, operation: str) -> None:
    """Surface asynchronous Compute Engine errors before waiting for metadata."""
    url = f"https://compute.googleapis.com/compute/v1/{zone}/operations/{operation}"
    for _ in range(60):
        result = request_json(session,"GET",url)
        if result.get("status") == "DONE":
            if result.get("error"):
                raise RuntimeError(f"Telegram VM metadata update failed: {result['error']}")
            return
        time.sleep(2)
    raise TimeoutError("Telegram VM metadata update did not finish")


def historical_handoff_complete() -> bool:
    """A finished scan and no claimable or leased history permit weekly-only operation."""
    database = Database(os.environ["FACE_CLOUD_SQL_INSTANCE"], os.environ["FACE_DB_USER"],
                        os.environ.get("FACE_DB_NAME", "face_index"),
                        os.environ.get("FACE_CLOUD_SQL_IP_TYPE", "PUBLIC"))
    try:
        connection = database.connect()
        try:
            cursor = connection.cursor()
            try:
                configured = os.environ.get("FACE_TELEGRAM_CHANNEL_IDS", "")
                expected = {int(value.removeprefix("-100")) for value in configured.split(",") if value}
                cursor.execute("SELECT channel_id,backfill_complete FROM telegram_channel_state")
                channels = cursor.fetchall()
                if expected:
                    complete = {int(ident) for ident,done in channels if done}
                    if not expected.issubset(complete):
                        return False
                elif len(channels) != 1 or not channels[0][1]:
                    return False
                cursor.execute("""SELECT EXISTS(SELECT 1 FROM telegram_media_item
                    WHERE state IN ('pending','leased','archived'))""")
                return not cursor.fetchone()[0]
            finally:
                cursor.close()
        finally:
            connection.close()
    finally:
        database.close()


def historical_work_health() -> tuple[bool, datetime.datetime | None]:
    """Read whether history is due and when the last item reached the queue."""
    database = Database(os.environ["FACE_CLOUD_SQL_INSTANCE"],os.environ["FACE_DB_USER"],
                        os.environ.get("FACE_DB_NAME","face_index"),
                        os.environ.get("FACE_CLOUD_SQL_IP_TYPE","PUBLIC"))
    try:
        connection = database.connect()
        try:
            cursor = connection.cursor()
            try:
                cursor.execute("""SELECT count(*) FILTER (WHERE
                    (state IN ('pending','archived') AND next_attempt_at<=now()) OR
                    (state='leased' AND lease_expires_at<now() AND next_attempt_at<=now())),
                    COALESCE(max(updated_at) FILTER (WHERE state='queued'),min(created_at))
                    FROM telegram_media_item""")
                ready,last_handoff = cursor.fetchone()
                configured = os.environ.get("FACE_TELEGRAM_CHANNEL_IDS", "")
                expected = {int(value.removeprefix("-100")) for value in configured.split(",") if value}
                if expected:
                    cursor.execute("SELECT channel_id FROM telegram_channel_state WHERE backfill_complete")
                    complete = {int(row[0]) for row in cursor.fetchall()}
                    if not expected.issubset(complete):
                        return True,None
                return ready > 0,last_handoff
            finally:
                cursor.close()
        finally:
            connection.close()
    finally:
        database.close()


def log_stall_if_due(last_handoff: datetime.datetime | None, *,
                     now: datetime.datetime | None = None) -> bool:
    now = now or datetime.datetime.now(datetime.timezone.utc)
    if last_handoff is None or now-last_handoff < datetime.timedelta(hours=24):
        return False
    print(json.dumps({"event":"telegram_backfill_stalled",
                      "last_handoff_at":last_handoff.isoformat()},sort_keys=True),flush=True)
    return True


def start(mode: str, pilot_ids: list[int] | None = None, *, scheduled: bool = False) -> dict:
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
    if scheduled and mode == "backfill":
        if historical_handoff_complete():
            schedule = (f"https://cloudscheduler.googleapis.com/v1/projects/{project}/locations/"
                        f"{os.environ['FACE_REGION']}/jobs/face-telegram-backfill:pause")
            request_json(session,"POST",schedule,json={})
            return {"state":"complete","action":"backfill_schedule_paused"}
        ready,last_handoff = historical_work_health()
        if not ready:
            return {"state":"deferred","action":"waiting_for_due_history"}
        log_stall_if_due(last_handoff)
    items["telegram-run-mode"] = mode
    if mode == "pilot":
        items["telegram-pilot-message-ids"] = ",".join(str(value) for value in pilot_ids)
    operation = request_json(session,"POST",url+"/setMetadata",json={
        "fingerprint":metadata["fingerprint"],
        "items":[{"key":key,"value":value} for key,value in sorted(items.items())]})
    wait_operation(session,f"projects/{project}/zones/{zone}",operation["name"])
    wait_metadata(session,url,{"telegram-run-mode":mode,
                               **({"telegram-pilot-message-ids":items["telegram-pilot-message-ids"]}
                                  if mode == "pilot" else {})})
    request_json(session,"POST",url+"/start")
    return {"state":"STARTING","action":"started","mode":mode}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode",choices=("backfill","weekly"))
    args = parser.parse_args()
    print(json.dumps(start(args.mode,scheduled=True),sort_keys=True))


if __name__ == "__main__":
    main()
