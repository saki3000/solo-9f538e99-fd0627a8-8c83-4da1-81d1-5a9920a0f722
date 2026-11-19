"""Shared configuration and the SQLite state plane.

Split-horizon design: two views of the same fixed name
  * ``factory`` -- only clients whose UDP source address falls inside the
    registered factory IPv4 CIDR use this view;
  * ``office``  -- every other client uses this view.

Each view has its own authoritative-endpoint settings (mode / A address /
delay) and its own cache with its own absolute TTL deadlines.  Nothing is
shared between the two views: a confirmed NXDOMAIN purges only that view's
old A, and an upstream timeout may only fall back on that view's stale A.

Three processes (web console / resolver / authoritative endpoint) share one
SQLite database in WAL mode:

  config   -- factory CIDR registration, written by the web console, read by
              the resolver per query (so CIDR changes affect answers that have
              not been sent yet).
  control  -- per-view desired behaviour of the authoritative endpoint.
  cache    -- per-view resolver cache.  Absolute epoch deadlines are stored,
              so a resolver restart can never extend the validity of an old A
              record; the stale window simply keeps counting down.
  query_log -- every client query the resolver answered, with its source and
               the view that was actually used for the answer.
  auth_log  -- every query the authoritative endpoint saw, the view it was
               handled as and the action it took.

Databases created by the pre-view version are upgraded transparently: the old
control row and the old cache row belong to the office view, the old log rows
are tagged ``office``, and the stored cache deadlines are kept byte-for-byte
so the cache lifetime is unchanged.
"""
from __future__ import annotations

import fcntl
import ipaddress
import os
import sqlite3
import time

# --------------------------------------------------------------------------
# Views
# --------------------------------------------------------------------------
FACTORY = "factory"
OFFICE = "office"
VIEWS = (FACTORY, OFFICE)

# --------------------------------------------------------------------------
# Configuration (environment overridable; defaults are the spec values).
# --------------------------------------------------------------------------
FIXED_DOMAIN = os.environ.get("FIXED_DOMAIN", "service.example").strip().rstrip(".")
FQDN = FIXED_DOMAIN + "."

DB_PATH = os.environ.get("DB_PATH", "/data/app.db")

FRESH_TTL = float(os.environ.get("FRESH_TTL", "5"))         # successful answers are fresh for 5s
STALE_WINDOW = float(os.environ.get("STALE_WINDOW", "20"))  # stale A usable <=20s after expiry
UPSTREAM_TIMEOUT = float(os.environ.get("UPSTREAM_TIMEOUT", "2.0"))

# Authoritative endpoint: one process, one UDP socket per view.  The resolver
# picks the port belonging to the client's view.
AUTH_HOST = os.environ.get("AUTH_HOST", "127.0.0.1")
AUTH_PORT_FACTORY = int(os.environ.get("AUTH_PORT_FACTORY", os.environ.get("AUTH_PORT", "5354")))
AUTH_PORT_OFFICE = int(os.environ.get("AUTH_PORT_OFFICE", "5355"))

RESOLVER_HOST = os.environ.get("RESOLVER_HOST", "127.0.0.1")
RESOLVER_PORT = int(os.environ.get("RESOLVER_PORT", "5353"))
WEB_PORT = int(os.environ.get("WEB_PORT", "8000"))

# Default per-view behaviour on a brand-new database.
DEFAULT_IP_FACTORY = os.environ.get("DEFAULT_IP_FACTORY", "10.10.1.10")
DEFAULT_IP_OFFICE = os.environ.get("DEFAULT_IP_OFFICE", "192.0.2.10")
DEFAULT_DELAY = float(os.environ.get("DEFAULT_DELAY", "3.0"))

# The two demo clients: distinct source addresses so the view decision can be
# observed end to end.  The registered default factory CIDR contains the
# factory client and excludes the office client.
FACTORY_CLIENT = os.environ.get("FACTORY_CLIENT", "127.0.0.11")
OFFICE_CLIENT = os.environ.get("OFFICE_CLIENT", "127.0.0.12")
DEFAULT_FACTORY_CIDR = os.environ.get("DEFAULT_FACTORY_CIDR", "127.0.0.11/32")

SCHEMA = """
CREATE TABLE IF NOT EXISTS config (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  factory_cidr TEXT NOT NULL,        -- "" means no factory network registered
  updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS control (
  view TEXT PRIMARY KEY CHECK (view IN ('factory', 'office')),
  mode TEXT NOT NULL,                -- a | nxdomain | delay | timeout
  ip TEXT NOT NULL,
  delay_seconds REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS cache (
  view TEXT PRIMARY KEY CHECK (view IN ('factory', 'office')),
  qname TEXT NOT NULL,
  rcode TEXT NOT NULL,               -- NOERROR | NXDOMAIN
  a_record TEXT,                     -- NULL once NXDOMAIN is confirmed (old A purged)
  fetched_at REAL NOT NULL,          -- last successful upstream answer (epoch)
  fresh_until REAL NOT NULL,         -- serve-fresh deadline (epoch)
  stale_until REAL,                  -- A only: last moment a stale A may be served
  nx_confirmed_at REAL
);
CREATE TABLE IF NOT EXISTS query_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  view TEXT,                         -- view actually used for the answer
  qname TEXT, qtype TEXT, source_ip TEXT, rcode TEXT, answers TEXT,
  source TEXT, detail TEXT
);
CREATE TABLE IF NOT EXISTS auth_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  view TEXT, qname TEXT, qtype TEXT, mode TEXT, action TEXT, detail TEXT
);
"""

_LOG_TABLES = ("query_log", "auth_log")


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


def _table_names(c: sqlite3.Connection) -> set[str]:
    return {
        r[0]
        for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }


def _create_fresh(c: sqlite3.Connection) -> None:
    c.executescript(SCHEMA)
    now = time.time()
    c.execute(
        "INSERT OR IGNORE INTO config(id, factory_cidr, updated_at) VALUES (1, ?, ?)",
        (DEFAULT_FACTORY_CIDR, now),
    )
    c.executemany(
        "INSERT OR IGNORE INTO control(view, mode, ip, delay_seconds, updated_at)"
        " VALUES (?, 'a', ?, ?, ?)",
        [
            (FACTORY, DEFAULT_IP_FACTORY, DEFAULT_DELAY, now),
            (OFFICE, DEFAULT_IP_OFFICE, DEFAULT_DELAY, now),
        ],
    )


def init_db() -> None:
    """Create the schema or upgrade a pre-view database in place.

    Legacy upgrade rules: old control settings and the old cache row become
    *office* state only; old log rows are tagged ``office``; the cache's
    absolute deadlines are copied unchanged, so the remaining cache lifetime
    is exactly what it was before the upgrade.
    """
    directory = os.path.dirname(DB_PATH)
    if directory:
        os.makedirs(directory, exist_ok=True)
    # The three services start concurrently and may open a legacy database at
    # the same moment.  Serialise all schema work with an advisory file lock
    # and re-check the layout *inside* the lock, so the legacy upgrade runs in
    # exactly one process.
    lock_path = DB_PATH + ".initlock"
    with open(lock_path, "w") as lock_f:
        fcntl.flock(lock_f, fcntl.LOCK_EX)
        with _connect() as c:
            tables = _table_names(c)
            if not tables:
                _create_fresh(c)
                return
            if "control" in tables:
                cols = {r[1] for r in c.execute("PRAGMA table_info(control)")}
                if "view" not in cols:
                    # Pre-view layout (single-row control/cache): upgrade in place.
                    _migrate_legacy(c)
                    return
            # Current schema (or a partial layout missing some tables): make
            # sure every table exists and seed any missing configuration row.
            c.executescript(SCHEMA)
            c.execute(
                "INSERT OR IGNORE INTO config(id, factory_cidr, updated_at)"
                " VALUES (1, ?, ?)",
                (DEFAULT_FACTORY_CIDR, time.time()),
            )
            c.executemany(
                "INSERT OR IGNORE INTO control(view, mode, ip, delay_seconds,"
                " updated_at) VALUES (?, 'a', ?, ?, ?)",
                [
                    (FACTORY, DEFAULT_IP_FACTORY, DEFAULT_DELAY, time.time()),
                    (OFFICE, DEFAULT_IP_OFFICE, DEFAULT_DELAY, time.time()),
                ],
            )


def _migrate_legacy(c: sqlite3.Connection) -> None:
    """Upgrade the single-view schema (control id=1, cache id=1) to views."""
    c.execute("ALTER TABLE control RENAME TO control_old")
    c.execute("ALTER TABLE cache RENAME TO cache_old")
    c.execute("ALTER TABLE query_log RENAME TO query_log_old")
    c.execute("ALTER TABLE auth_log RENAME TO auth_log_old")
    c.executescript(SCHEMA)
    now = time.time()
    # No factory network is registered after an upgrade: only the office view
    # exists conceptually until the operator registers one.
    c.execute(
        "INSERT INTO config(id, factory_cidr, updated_at) VALUES (1, '', ?)", (now,)
    )
    # Old settings -> office view; factory view gets defaults.
    c.execute(
        "INSERT INTO control(view, mode, ip, delay_seconds, updated_at)"
        " SELECT 'office', mode, ip, delay_seconds, updated_at FROM control_old"
    )
    c.execute(
        "INSERT OR IGNORE INTO control(view, mode, ip, delay_seconds, updated_at)"
        " VALUES (?, 'a', ?, ?, ?)",
        (FACTORY, DEFAULT_IP_FACTORY, DEFAULT_DELAY, now),
    )
    # Old cache -> office view, every deadline copied unchanged.
    c.execute(
        "INSERT INTO cache(view, qname, rcode, a_record, fetched_at, fresh_until,"
        "                 stale_until, nx_confirmed_at)"
        " SELECT 'office', qname, rcode, a_record, fetched_at, fresh_until,"
        "        stale_until, nx_confirmed_at FROM cache_old"
    )
    # Old logs -> office view (the legacy schema had no view/source_ip columns).
    c.execute(
        "INSERT INTO query_log(ts, view, qname, qtype, source_ip, rcode, answers,"
        "                     source, detail)"
        " SELECT ts, 'office', qname, qtype, NULL, rcode, answers, source, detail"
        " FROM query_log_old"
    )
    c.execute(
        "INSERT INTO auth_log(ts, view, qname, qtype, mode, action, detail)"
        " SELECT ts, 'office', qname, qtype, mode, action, detail FROM auth_log_old"
    )
    for old in ("control_old", "cache_old", "query_log_old", "auth_log_old"):
        c.execute(f"DROP TABLE {old}")


# --------------------------------------------------------------------------
# View selection (resolver) -- read on every query, so CIDR changes take
# effect even for answers that have not been sent yet.
# --------------------------------------------------------------------------
def select_view(source_ip: str) -> str:
    """Return the view for a client UDP source address.

    Only an address inside the registered factory IPv4 CIDR uses the factory
    view; everything else (including an unregistered/empty CIDR) is office.
    """
    cidr = get_factory_cidr()
    if not cidr:
        return OFFICE
    try:
        net = ipaddress.ip_network(cidr, strict=False)
        ip = ipaddress.ip_address(source_ip)
    except ValueError:
        return OFFICE
    if ip.version != 4 or net.version != 4:
        return OFFICE
    return FACTORY if ip in net else OFFICE


def get_factory_cidr() -> str:
    with _connect() as c:
        row = c.execute("SELECT factory_cidr FROM config WHERE id = 1").fetchone()
        return row[0] if row else ""


def set_factory_cidr(cidr: str) -> None:
    """Validate and persist the factory CIDR.  Raises ValueError on bad input;
    on any failure the previously saved configuration stays in place."""
    cidr = (cidr or "").strip()
    if cidr:
        try:
            net = ipaddress.ip_network(cidr, strict=False)
        except ValueError as exc:
            raise ValueError(f"bad IPv4 CIDR {cidr!r}: {exc}") from None
        if net.version != 4:
            raise ValueError("only IPv4 CIDRs are supported")
    with _connect() as c:
        c.execute(
            "UPDATE config SET factory_cidr = ?, updated_at = ? WHERE id = 1",
            (cidr, time.time()),
        )


# --------------------------------------------------------------------------
# control table (web writes, authoritative endpoint reads per query)
# --------------------------------------------------------------------------
def _check_view(view: str) -> None:
    if view not in VIEWS:
        raise ValueError(f"unknown view {view!r}")


def get_control(view: str) -> dict | None:
    _check_view(view)
    with _connect() as c:
        row = c.execute(
            "SELECT * FROM control WHERE view = ?", (view,)
        ).fetchone()
        return dict(row) if row else None


def get_all_controls() -> dict[str, dict]:
    with _connect() as c:
        rows = c.execute("SELECT * FROM control").fetchall()
        return {r["view"]: dict(r) for r in rows}


def set_control(view: str, mode: str, ip: str, delay_seconds: float) -> None:
    _check_view(view)
    with _connect() as c:
        c.execute(
            "UPDATE control SET mode = ?, ip = ?, delay_seconds = ?, updated_at = ?"
            " WHERE view = ?",
            (mode, ip, float(delay_seconds), time.time(), view),
        )


# --------------------------------------------------------------------------
# cache table (resolver only; one independent row per view)
# --------------------------------------------------------------------------
def get_cache(view: str) -> dict | None:
    _check_view(view)
    with _connect() as c:
        row = c.execute(
            "SELECT * FROM cache WHERE view = ?", (view,)
        ).fetchone()
        return dict(row) if row else None


def get_all_caches() -> dict[str, dict]:
    with _connect() as c:
        rows = c.execute("SELECT * FROM cache").fetchall()
        return {r["view"]: dict(r) for r in rows}


def put_cache_a(view: str, ip: str, now: float) -> None:
    """Store a freshly fetched A record for one view: fresh for FRESH_TTL,
    then stale-usable for STALE_WINDOW more seconds.  Absolute epochs are
    persisted, so a restart does not extend either deadline."""
    _check_view(view)
    with _connect() as c:
        c.execute(
            "INSERT INTO cache(view, qname, rcode, a_record, fetched_at,"
            "                 fresh_until, stale_until, nx_confirmed_at)"
            " VALUES (?, ?, 'NOERROR', ?, ?, ?, ?, NULL)"
            " ON CONFLICT(view) DO UPDATE SET"
            "   qname = excluded.qname, rcode = 'NOERROR',"
            "   a_record = excluded.a_record, fetched_at = excluded.fetched_at,"
            "   fresh_until = excluded.fresh_until, stale_until = excluded.stale_until,"
            "   nx_confirmed_at = NULL",
            (view, FQDN, ip, now, now + FRESH_TTL, now + FRESH_TTL + STALE_WINDOW),
        )


def put_cache_nxdomain(view: str, now: float) -> None:
    """Confirm NXDOMAIN for one view.  That view's old A record is purged
    immediately and durably: from this moment no answer in this view may
    contain the old A again, and NXDOMAIN itself is only cached fresh (never
    used as a stale backup).  The other view's cache is untouched."""
    _check_view(view)
    with _connect() as c:
        c.execute(
            "INSERT INTO cache(view, qname, rcode, a_record, fetched_at,"
            "                 fresh_until, stale_until, nx_confirmed_at)"
            " VALUES (?, ?, 'NXDOMAIN', NULL, ?, ?, NULL, ?)"
            " ON CONFLICT(view) DO UPDATE SET"
            "   qname = excluded.qname, rcode = 'NXDOMAIN', a_record = NULL,"
            "   fetched_at = excluded.fetched_at, fresh_until = excluded.fresh_until,"
            "   stale_until = NULL, nx_confirmed_at = excluded.nx_confirmed_at",
            (view, FQDN, now, now + FRESH_TTL, now),
        )


# --------------------------------------------------------------------------
# logs
# --------------------------------------------------------------------------
def _log(table: str, columns: tuple[str, ...], values: tuple) -> None:
    assert table in _LOG_TABLES
    cols = ", ".join(columns)
    marks = ", ".join("?" for _ in columns)
    with _connect() as c:
        c.execute(f"INSERT INTO {table}({cols}) VALUES ({marks})", values)
        c.execute(
            f"DELETE FROM {table} WHERE id NOT IN"
            f" (SELECT id FROM {table} ORDER BY id DESC LIMIT 300)"
        )


def log_query(view, qname, qtype, source_ip, rcode, answers, source, detail) -> None:
    _log(
        "query_log",
        ("ts", "view", "qname", "qtype", "source_ip", "rcode", "answers",
         "source", "detail"),
        (time.time(), view, qname, qtype, source_ip, rcode, answers, source, detail),
    )


def log_auth(view, qname, qtype, mode, action, detail) -> None:
    _log(
        "auth_log",
        ("ts", "view", "qname", "qtype", "mode", "action", "detail"),
        (time.time(), view, qname, qtype, mode, action, detail),
    )


def recent(table: str, limit: int = 15) -> list[dict]:
    assert table in _LOG_TABLES
    with _connect() as c:
        rows = c.execute(
            f"SELECT * FROM {table} ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]
