#!/usr/bin/env python3
"""Grant the Telegram schedule controller read-only access to handoff state."""

from __future__ import annotations

import argparse
from pathlib import Path

from google.cloud import secretmanager
from google.cloud.sql.connector import Connector, IPTypes


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", default="teak-banner-dome")
    parser.add_argument("--instance", default="teak-banner-dome:us-central1:face-batch-pg")
    parser.add_argument("--database", default="face_index")
    parser.add_argument("--controller-user", required=True)
    args = parser.parse_args()
    secret = secretmanager.SecretManagerServiceClient().access_secret_version(request={
        "name": f"projects/{args.project}/secrets/face-batch-postgres-admin-password/versions/latest"
    }).payload.data.decode().strip()
    with Connector() as connector:
        connection = connector.connect(args.instance,"pg8000",user="postgres",password=secret,
                                       db=args.database,ip_type=IPTypes.PUBLIC)
        try:
            cursor = connection.cursor()
            try:
                cursor.execute("SELECT set_config('thundercloud.app_user', %s, true)",
                               (args.controller_user,))
                cursor.execute((Path(__file__).with_name("telegram_controller_grants.sql")).read_text())
                connection.commit()
            except Exception:
                connection.rollback()
                raise
            finally:
                cursor.close()
        finally:
            connection.close()
    print("Telegram controller read-only grants applied")


if __name__ == "__main__":
    main()
