"""The one guard for PostgreSQL targets that tests may mutate destructively (test-only).

The shared fixture downgrades the whole schema to ``base`` and the preparation harness
reserves execution claims. Both must touch only the disposable test database named by
``MPESA_TEST_POSTGRES_URL``. A target is authorized in two stages, both before any
destructive statement:

**Static** (``approved_target``), before any connection exists. The URL itself must be a
plain ``postgresql+psycopg`` URL to a loopback host (``localhost``, ``127.0.0.1`` or
``::1``) with an explicit port and a ``[A-Za-z0-9_]+_test`` database name, and with **no
query string at all**: every libpq target override (``host``, ``hostaddr``, ``port``,
``dbname``, ``service``, ``options`` and the rest, including percent-encoded or repeated
keys) is refused rather than stripped. No libpq environment variable that could redirect
or alter the connection (``PGHOST``, ``PGHOSTADDR``, ``PGSERVICE``, ...) may be set. The
driver arguments SQLAlchemy will actually pass to psycopg are recomputed and must equal
the URL's host, port and database exactly. Unix-domain sockets and multiple hosts are
not supported. ``SQLAlchemy URL.host`` alone is never trusted.

**Live** (``verify_live_target``), on the very connection that then performs the
destructive work. ``current_database()`` must equal the approved name, the server must
report a non-public address (``inet_server_addr()``; ``NULL``, i.e. a Unix socket, is
refused), and the database must carry ``DISPOSABLE_MARKER`` as its comment. A database
with no user tables at all may be marked when the caller allows it (the shared fixture
does, so a fresh CI service container works without setup); a database that holds data
but no marker is always refused.

Limits: through Docker port mapping PostgreSQL reports its container bridge address, so
a loopback server address cannot be required, and a private address is not proof of
locality. A local proxy or tunnel to a remote server cannot be detected by address.
The marker is what establishes intent: a production database never carries it, and it
is applied automatically only to a database with nothing in it. Nothing here proves a
database is disposable beyond that explicit marking.
"""

from __future__ import annotations

import ipaddress
import os
import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass

from psycopg.adapt import AdaptersMap
from sqlalchemy import Connection, create_engine, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.pool import NullPool

DISPOSABLE_MARKER = "mpesa-mcp-server:disposable-test-database"
APPROVED_DRIVER = "postgresql+psycopg"
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
DATABASE_NAME = re.compile(r"[A-Za-z0-9_]{1,63}")
USER_NAME = re.compile(r"[A-Za-z0-9_.-]{1,63}")
LIBPQ_TARGET_ENVIRONMENT = frozenset(
    {
        "PGHOST",
        "PGHOSTADDR",
        "PGPORT",
        "PGDATABASE",
        "PGSERVICE",
        "PGSERVICEFILE",
        "PGSYSCONFDIR",
        "PGOPTIONS",
        "PGTARGETSESSIONATTRS",
        "PGLOADBALANCEHOSTS",
    }
)
ALLOWED_DRIVER_ARGUMENTS = frozenset({"host", "port", "dbname", "user", "password"})
LOCAL_SERVER_NETWORKS = tuple(
    ipaddress.ip_network(network)
    for network in (
        "127.0.0.0/8",  # loopback
        "::1/128",
        "10.0.0.0/8",  # RFC 1918, including Docker bridge networks behind port mapping
        "172.16.0.0/12",
        "192.168.0.0/16",
        "fc00::/7",  # IPv6 unique local
    )
)
"""Server addresses accepted from ``inet_server_addr()``. Not proof of locality."""


class UnsafeDatabaseTargetError(RuntimeError):
    """The target could not be positively verified as the disposable test database."""


@dataclass(frozen=True)
class ApprovedTarget:
    host: str
    port: int
    database: str
    username: str


def approved_target(
    raw_url: str | URL, *, environ: Mapping[str, str] | None = None
) -> ApprovedTarget:
    """Statically validate a target; raise ``UnsafeDatabaseTargetError`` on any doubt."""

    environment = os.environ if environ is None else environ
    overrides = sorted(name for name in LIBPQ_TARGET_ENVIRONMENT if environment.get(name))
    if overrides:
        raise UnsafeDatabaseTargetError(
            "libpq connection-target environment variables are set: " + ", ".join(overrides)
        )
    try:
        url = raw_url if isinstance(raw_url, URL) else make_url(raw_url)
    except (ArgumentError, ValueError) as exc:
        raise UnsafeDatabaseTargetError("not a database URL") from exc
    if url.drivername != APPROVED_DRIVER:
        raise UnsafeDatabaseTargetError(f"driver must be {APPROVED_DRIVER}")
    if url.query:
        raise UnsafeDatabaseTargetError("query-string connection parameters are not allowed")
    host, port, database, username = url.host, url.port, url.database, url.username
    if host not in LOOPBACK_HOSTS:
        raise UnsafeDatabaseTargetError("host must be a single loopback address")
    if not isinstance(port, int) or not 0 < port < 65536:
        raise UnsafeDatabaseTargetError("an explicit port is required")
    if not database or not DATABASE_NAME.fullmatch(database) or not database.endswith("_test"):
        raise UnsafeDatabaseTargetError("database name must be a plain name ending in _test")
    if not username or not USER_NAME.fullmatch(username):
        raise UnsafeDatabaseTargetError("a plain user name is required")

    # What psycopg will actually receive must be exactly what was validated.
    engine = create_engine(url, poolclass=NullPool)
    try:
        args, kwargs = engine.dialect.create_connect_args(url)
    finally:
        engine.dispose()
    # psycopg's dialect also passes ``context`` (its type-adapter map), which is not a
    # connection target; anything else is refused.
    adapters = kwargs.pop("context", None)
    if adapters is not None and not isinstance(adapters, AdaptersMap):
        raise UnsafeDatabaseTargetError("unexpected driver connection context")
    if args or not set(kwargs) <= ALLOWED_DRIVER_ARGUMENTS:
        raise UnsafeDatabaseTargetError("unexpected driver connection arguments")
    if (kwargs.get("host"), kwargs.get("port"), kwargs.get("dbname")) != (host, port, database):
        raise UnsafeDatabaseTargetError("driver connection arguments differ from the URL")
    return ApprovedTarget(host=host, port=port, database=database, username=username)


def require_target(url: str | URL, expected: ApprovedTarget) -> ApprovedTarget:
    """Validate ``url`` statically and require it to name exactly ``expected``."""

    target = approved_target(url)
    if target != expected:
        raise UnsafeDatabaseTargetError("target differs from MPESA_TEST_POSTGRES_URL")
    return target


def verify_live_target(
    connection: Connection, target: ApprovedTarget, *, mark_pristine: bool
) -> None:
    """Verify the connected database before any destructive statement runs on it."""

    database, server_address, marker = connection.execute(
        text(
            "SELECT current_database(), inet_server_addr(),"
            " shobj_description(d.oid, 'pg_database')"
            " FROM pg_database d WHERE d.datname = current_database()"
        )
    ).one()
    if database != target.database:
        raise UnsafeDatabaseTargetError("connected to a different database")
    if server_address is None:
        raise UnsafeDatabaseTargetError("server address unknown (Unix sockets are not allowed)")
    address = ipaddress.ip_address(str(server_address))
    if not any(address in network for network in LOCAL_SERVER_NETWORKS):
        raise UnsafeDatabaseTargetError("server reports a non-local network address")
    if marker == DISPOSABLE_MARKER:
        return
    if not mark_pristine or _user_tables(connection) != 0:
        raise UnsafeDatabaseTargetError(
            "database is not marked as a disposable test database; mark it with "
            f"COMMENT ON DATABASE {target.database} IS '{DISPOSABLE_MARKER}'"
        )
    # Nothing to lose: mark the empty database as this suite's disposable database.
    connection.execute(text(f"COMMENT ON DATABASE \"{database}\" IS '{DISPOSABLE_MARKER}'"))
    connection.commit()


@contextmanager
def verified_connection(raw_url: str) -> Iterator[Connection]:
    """Yield one connection to ``raw_url``, verified statically and live.

    Destructive work must run on this connection itself, so there is no gap between
    verification and use.
    """

    target = approved_target(raw_url)
    engine = create_engine(raw_url, poolclass=NullPool)
    try:
        with engine.connect() as connection:
            verify_live_target(connection, target, mark_pristine=True)
            connection.commit()  # leave no open transaction for the caller
            yield connection
    finally:
        engine.dispose()


def _user_tables(connection: Connection) -> int:
    return int(
        connection.execute(
            text(
                "SELECT count(*) FROM pg_class c"
                " JOIN pg_namespace n ON n.oid = c.relnamespace"
                " WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f')"
                " AND n.nspname NOT IN ('pg_catalog', 'information_schema')"
                " AND n.nspname NOT LIKE 'pg_toast%'"
            )
        ).scalar_one()
    )
