import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from worker.db import Database, retry_connection_capacity


def test_database_connection_capacity_recovers_without_failing_run():
    attempts = 0
    now = [0]

    def connect():
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise RuntimeError({"C": "53300"})
        return "connected"

    def sleep(seconds):
        now[0] += seconds

    assert retry_connection_capacity(connect, clock=lambda: now[0], sleep=sleep) == "connected"
    assert attempts == 3
    assert now[0] == 10


def test_database_selects_private_connector_path():
    database = Database("project:region:instance", "user", "db", "PRIVATE")
    connector_class = Mock()
    ip_types = SimpleNamespace(PUBLIC="public", PRIVATE="private")
    connector_module = ModuleType("google.cloud.sql.connector")
    connector_module.Connector = connector_class
    connector_module.IPTypes = ip_types
    modules = {
        "google": ModuleType("google"),
        "google.cloud": ModuleType("google.cloud"),
        "google.cloud.sql": ModuleType("google.cloud.sql"),
        "google.cloud.sql.connector": connector_module,
    }
    with patch.dict(sys.modules, modules):
        database.connect()
    connector_class.return_value.connect.assert_called_once_with(
        "project:region:instance",
        "pg8000",
        user="user",
        db="db",
        enable_iam_auth=True,
        ip_type=ip_types.PRIVATE,
    )


def test_database_rejects_unknown_connector_path():
    with pytest.raises(ValueError, match="PUBLIC or PRIVATE"):
        Database("instance", "user", "db", "INTERNAL")


class RankingCursor:
    def __init__(self):
        self.results = []
        self.statements = []

    def execute(self, statement, parameters):
        self.statements.append((statement, parameters))
        self.results = (
            [("b-subject", 0.8, "label-b", 4), ("a-subject", 0.8, None, 9)]
            if "FROM subject s\n" in statement
            else []
        )

    def fetchall(self):
        return self.results


def test_rank_subjects_filters_version_and_has_deterministic_tie_break():
    cursor = RankingCursor()
    ranked = Database.rank_subjects(cursor, [1, 0], "adaface-v1", 2)
    sql, parameters = cursor.statements[0]
    assert "model_version = %s" in sql
    assert "subject_id" in sql.split("ORDER BY", 1)[1]
    assert parameters[1] == "adaface-v1"
    assert [candidate.subject_id for candidate in ranked] == ["b-subject", "a-subject"]
    assert ranked[0].display_name == "label-b"
    assert [candidate.compared_subject_version for candidate in ranked] == [4, 9]
