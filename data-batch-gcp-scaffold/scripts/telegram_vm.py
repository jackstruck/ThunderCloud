#!/usr/bin/env python3
"""Start one gated Telegram VM pass using the current developer ADC."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0,str(ROOT))

from worker.telegram_controller import start


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode",choices=("inventory","pilot","backfill","weekly","status"))
    parser.add_argument("--message-ids",help="Comma-separated inventory message IDs; required for pilot")
    args = parser.parse_args()
    pilot_ids = None
    if args.message_ids:
        try:
            pilot_ids = [int(value) for value in args.message_ids.split(",")]
        except ValueError:
            parser.error("--message-ids must contain positive integers separated by commas")
    if args.mode == "pilot" and not pilot_ids:
        parser.error("pilot requires --message-ids from the inventory summary")
    if args.mode != "pilot" and pilot_ids is not None:
        parser.error("--message-ids is only valid for pilot")
    os.environ.setdefault("FACE_PROJECT_ID","teak-banner-dome")
    os.environ.setdefault("FACE_TELEGRAM_ZONE","us-central1-a")
    os.environ.setdefault("FACE_TELEGRAM_VM","face-telegram-import")
    print(json.dumps(start(args.mode,pilot_ids),sort_keys=True))


if __name__ == "__main__":
    main()
