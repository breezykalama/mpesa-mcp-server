"""Tests for the disposable PostgreSQL target guard used by destructive test fixtures.

All hostile targets are exercised statically or against fake connections; nothing here
connects to a real database.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from tests.integration import postgres_support, postgres_target
from tests.integration.postgres_target import (
    DISPOSABLE_MARKER,
    LIBPQ_TARGET_ENVIRONMENT,
    UnsafeDatabaseTargetError,
    approved_target,
    verify_live_target,
)

APPROVED = "postgresql+psycopg://ci_test:ci_test@127.0.0.1:15432/mpesa_ci_test"
BYPASS = "postgresql+psycopg://user:password@127.0.0.1:15432/payments_test?host=remote.example.test"


@pytest.fixture(autouse=True)
def clean_libpq_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in LIBPQ_TARGET_ENVIRONMENT:
        monkeypatch.delenv(name, raising=False)


# --- The reproduced bypass, against the original guard entry point -------------------------


def test_reported_query_host_override_is_rejected_by_the_shared_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(postgres_support.POSTGRES_URL_ENV, BYPASS)

    with pytest.raises(pytest.fail.Exception):
        postgres_support.disposable_postgres_url()


# --- Static validation of the configured target --------------------------------------------


def test_the_legitimate_local_test_database_is_approved() -> None:
    target = approved_target(APPROVED)

    assert (target.host, target.port, target.database, target.username) == (
        "127.0.0.1",
        15432,
        "mpesa_ci_test",
        "ci_test",
    )
    assert (
        approved_target("postgresql+psycopg://ci_test:ci_test@localhost:5432/mpesa_ci_test").host
        == "localhost"
    )


@pytest.mark.parametrize(
    "url",
    [
        BYPASS,
        f"{APPROVED}?host=remote.example.test",
        f"{APPROVED}?hostaddr=203.0.113.7",
        f"{APPROVED}?port=6543",
        f"{APPROVED}?dbname=payments",
        f"{APPROVED}?service=production",
        f"{APPROVED}?options=-c%20search_path%3Dprod",
        f"{APPROVED}?%68ost=remote.example.test",  # percent-encoded "host"
        f"{APPROVED}?host=127.0.0.1&host=remote.example.test",  # repeated key
        f"{APPROVED}?sslmode=disable",  # any query key is refused, fail closed
        f"{APPROVED}?passfile=/tmp/x",
        f"{APPROVED}?target_session_attrs=any",
    ],
    ids=[
        "reported-bypass",
        "host",
        "hostaddr",
        "port",
        "dbname",
        "service",
        "options",
        "encoded-key",
        "repeated-key",
        "unrelated-key",
        "passfile",
        "target-session-attrs",
    ],
)
def test_query_string_overrides_are_rejected(url: str) -> None:
    with pytest.raises(UnsafeDatabaseTargetError):
        approved_target(url)


@pytest.mark.parametrize(
    "url",
    [
        "postgresql+psycopg://u:p@db.example.test:5432/mpesa_ci_test",
        "postgresql+psycopg://u:p@203.0.113.7:5432/mpesa_ci_test",
        "postgresql+psycopg://u:p@10.0.0.5:5432/mpesa_ci_test",
        "postgresql+psycopg://u:p@127.0.0.1,remote.example.test:5432/mpesa_ci_test",
        "postgresql+psycopg://u:p@/mpesa_ci_test?host=/var/run/postgresql",
        "postgresql+psycopg://u:p@/mpesa_ci_test",
        "postgresql+psycopg://u:p@127.0.0.1/mpesa_ci_test",
        "postgresql+psycopg://u:p@127.0.0.1:5432/payments",
        "postgresql+psycopg://u:p@127.0.0.1:5432/host%3Dremote%20dbname%3Dx_test",
        "postgresql+psycopg://u:p@127.0.0.1:5432/",
        "postgresql+asyncpg://u:p@127.0.0.1:5432/mpesa_ci_test",
        "mysql+pymysql://u:p@127.0.0.1:5432/mpesa_ci_test",
        "not a url",
    ],
    ids=[
        "remote-hostname",
        "remote-ip",
        "private-ip",
        "multiple-hosts",
        "unix-socket-query",
        "default-socket",
        "implicit-port",
        "non-test-name",
        "conninfo-in-dbname",
        "no-database",
        "other-driver",
        "other-dialect",
        "garbage",
    ],
)
def test_unsafe_targets_are_rejected(url: str) -> None:
    with pytest.raises(UnsafeDatabaseTargetError):
        approved_target(url)


@pytest.mark.parametrize("variable", sorted(LIBPQ_TARGET_ENVIRONMENT))
def test_libpq_environment_overrides_are_rejected(
    monkeypatch: pytest.MonkeyPatch, variable: str
) -> None:
    monkeypatch.setenv(variable, "remote.example.test")

    with pytest.raises(UnsafeDatabaseTargetError):
        approved_target(APPROVED)


def test_effective_driver_arguments_must_match_the_url(monkeypatch: pytest.MonkeyPatch) -> None:
    # A dialect that would add or change connection arguments is refused.
    from sqlalchemy.dialects.postgresql.psycopg import PGDialect_psycopg

    original = PGDialect_psycopg.create_connect_args

    def redirected(self: Any, url: Any) -> Any:
        args, kwargs = original(self, url)
        return args, {**kwargs, "host": "remote.example.test"}

    monkeypatch.setattr(PGDialect_psycopg, "create_connect_args", redirected)

    with pytest.raises(UnsafeDatabaseTargetError):
        approved_target(APPROVED)


# --- Live verification against fake connections ------------------------------------------


class FakeResult:
    def __init__(self, value: Any) -> None:
        self._value = value

    def one(self) -> Any:
        return self._value

    def scalar_one(self) -> Any:
        return self._value


class FakeConnection:
    """Answers the guard's queries; records any statement that would mutate."""

    def __init__(
        self,
        *,
        database: str = "mpesa_ci_test",
        server_address: str | None = "172.17.0.2",
        marker: str | None = DISPOSABLE_MARKER,
        user_tables: int = 3,
    ) -> None:
        self.database = database
        self.server_address = server_address
        self.marker = marker
        self.user_tables = user_tables
        self.mutations: list[str] = []
        self.committed = False

    def execute(self, statement: Any, *_args: Any, **_kwargs: Any) -> FakeResult:
        sql = str(statement)
        if sql.startswith("COMMENT ON DATABASE"):
            self.mutations.append(sql)
            self.marker = DISPOSABLE_MARKER
            return FakeResult(None)
        if "count(*)" in sql:
            return FakeResult(self.user_tables)
        return FakeResult((self.database, self.server_address, self.marker))

    def commit(self) -> None:
        self.committed = True


def test_marked_local_database_passes_live_verification() -> None:
    connection = FakeConnection()

    verify_live_target(connection, approved_target(APPROVED), mark_pristine=False)  # type: ignore[arg-type]

    assert connection.mutations == []


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"database": "payments"}, "database"),
        ({"database": "other_test"}, "database"),
        ({"server_address": "203.0.113.7"}, "address"),
        ({"server_address": "8.8.8.8"}, "address"),
        ({"server_address": None}, "address"),
        ({"marker": None}, "marker"),
        ({"marker": "something else"}, "marker"),
    ],
    ids=[
        "non-test-name",
        "wrong-test-name",
        "remote-documentation-address",
        "public-address",
        "unix-socket-or-unknown",
        "unmarked-in-use-database",
        "wrong-marker",
    ],
)
def test_live_verification_rejects_the_wrong_target(overrides: dict[str, Any], reason: str) -> None:
    connection = FakeConnection(**overrides)

    with pytest.raises(UnsafeDatabaseTargetError):
        verify_live_target(connection, approved_target(APPROVED), mark_pristine=True)  # type: ignore[arg-type]
    assert connection.mutations == []


def test_a_pristine_unmarked_database_is_marked_then_accepted() -> None:
    connection = FakeConnection(marker=None, user_tables=0)

    verify_live_target(connection, approved_target(APPROVED), mark_pristine=True)  # type: ignore[arg-type]

    assert connection.mutations == [
        f"COMMENT ON DATABASE \"mpesa_ci_test\" IS '{DISPOSABLE_MARKER}'"
    ]


def test_a_pristine_database_is_never_marked_without_permission() -> None:
    connection = FakeConnection(marker=None, user_tables=0)

    with pytest.raises(UnsafeDatabaseTargetError):
        verify_live_target(connection, approved_target(APPROVED), mark_pristine=False)  # type: ignore[arg-type]
    assert connection.mutations == []


def test_a_loopback_tunnel_still_needs_the_marker() -> None:
    # A local proxy or tunnel to a remote server is indistinguishable by address (the
    # server may report loopback). The explicit marker is what it cannot fake.
    connection = FakeConnection(server_address="127.0.0.1", marker=None, user_tables=12)

    with pytest.raises(UnsafeDatabaseTargetError):
        verify_live_target(connection, approved_target(APPROVED), mark_pristine=True)  # type: ignore[arg-type]


# --- The shared fixture refuses before any schema reset -------------------------------------


@pytest.fixture
def forbid_migrations(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    def forbidden(*_args: Any, **_kwargs: Any) -> None:
        calls.append("migration")
        raise AssertionError("schema reset ran before the target was authorized")

    monkeypatch.setattr(postgres_support.command, "downgrade", forbidden)
    monkeypatch.setattr(postgres_support.command, "upgrade", forbidden)
    return calls


def test_schema_reset_refuses_the_bypass_before_connecting(
    monkeypatch: pytest.MonkeyPatch, forbid_migrations: list[str]
) -> None:
    def no_engine(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("a rejected target must not even be connected to")

    monkeypatch.setattr(postgres_target, "create_engine", no_engine)

    with pytest.raises(UnsafeDatabaseTargetError):
        postgres_support.reset_disposable_schema(BYPASS, monkeypatch)
    assert forbid_migrations == []


def test_schema_reset_refuses_a_target_that_fails_live_verification(
    monkeypatch: pytest.MonkeyPatch, forbid_migrations: list[str]
) -> None:
    connection = FakeConnection(database="production_test", marker=None, user_tables=40)

    @contextmanager
    def fake_connection(_url: str) -> Iterator[Any]:
        target = approved_target(_url)
        verify_live_target(connection, target, mark_pristine=True)  # type: ignore[arg-type]
        yield connection

    monkeypatch.setattr(postgres_support, "verified_connection", fake_connection)

    with pytest.raises(UnsafeDatabaseTargetError):
        postgres_support.reset_disposable_schema(APPROVED, monkeypatch)
    assert forbid_migrations == []


def test_schema_reset_runs_on_the_verified_connection_itself(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    verified = FakeConnection()
    used: list[Any] = []

    @contextmanager
    def fake_connection(_url: str) -> Iterator[Any]:
        verify_live_target(verified, approved_target(_url), mark_pristine=True)  # type: ignore[arg-type]
        yield verified

    def record(config: Any, _revision: str) -> None:
        used.append(config.attributes.get("connection"))

    monkeypatch.setattr(postgres_support, "verified_connection", fake_connection)
    monkeypatch.setattr(postgres_support.command, "downgrade", record)
    monkeypatch.setattr(postgres_support.command, "upgrade", record)

    postgres_support.reset_disposable_schema(APPROVED, monkeypatch)

    # Both the downgrade and the upgrade ran on the connection that was verified.
    assert used == [verified, verified]
