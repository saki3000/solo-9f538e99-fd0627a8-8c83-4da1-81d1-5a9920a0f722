#!/usr/bin/env python3
"""End-to-end self-test for the split-horizon serve-stale DNS system.

Spawns auth + resolver + web on loopback with the production timing
parameters (fresh TTL 5s, stale window 20s, upstream timeout 2s).  Two demo
clients use distinct loopback source addresses:

  factory client 127.0.0.11 -- inside the registered factory CIDR
  office  client 127.0.0.12 -- outside it

Scenarios:

  A. source-address view selection (factory CIDR match -> factory view)
  B. independent per-view upstream + cache (same name, different answers/TTL)
  C. NXDOMAIN purges only that view's old A; timeout falls back only on that
     view's stale A
  D. CIDR change applies to answers not yet sent; unchanged clients keep
     their original view's cache
  E. failed/invalid CIDR save keeps the previous configuration
  F. resolver restart answers from saved settings and keeps the original
     absolute cache deadlines
  G. upgrade of a legacy (pre-view) data volume: old settings and cache move
     to the office view only, cache deadlines unchanged
  H. web console smoke test (page, CIDR/mode APIs, two-client queries)

Exits non-zero if any check fails.  Runtime: ~80s.
"""
from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from dnslib import QTYPE, RCODE, DNSRecord  # noqa: E402

DOMAIN = "service.example"
AUTH_F, AUTH_O, RES_PORT, WEB_PORT = 15354, 15355, 15353, 18000
FACTORY_CLIENT = "127.0.0.11"
OFFICE_CLIENT = "127.0.0.12"
FACTORY_CIDR_DEFAULT = "127.0.0.11/32"

TMP = tempfile.mkdtemp(prefix="dns-selftest-")
DB = os.path.join(TMP, "app.db")


def make_env(db_path: str) -> dict:
    env = dict(os.environ)
    env.update(
        DB_PATH=db_path,
        FIXED_DOMAIN=DOMAIN,
        AUTH_HOST="127.0.0.1",
        AUTH_PORT_FACTORY=str(AUTH_F),
        AUTH_PORT_OFFICE=str(AUTH_O),
        RESOLVER_HOST="127.0.0.1",
        RESOLVER_PORT=str(RES_PORT),
        WEB_PORT=str(WEB_PORT),
        FRESH_TTL="5",
        STALE_WINDOW="20",
        UPSTREAM_TIMEOUT="2",
        DEFAULT_IP_FACTORY="10.10.1.10",
        DEFAULT_IP_OFFICE="192.0.2.10",
        DEFAULT_DELAY="3",
        FACTORY_CLIENT=FACTORY_CLIENT,
        OFFICE_CLIENT=OFFICE_CLIENT,
        DEFAULT_FACTORY_CIDR=FACTORY_CIDR_DEFAULT,
        PYTHONPATH=ROOT,
        PYTHONUNBUFFERED="1",
    )
    return env


env = make_env(DB)
procs: dict[str, subprocess.Popen] = {}
FAILS: list[str] = []


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def start(name: str, module: str) -> None:
    log = open(os.path.join(TMP, f"{name}.log"), "ab")
    procs[name] = subprocess.Popen(
        [sys.executable, "-m", module],
        cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
    )


def stop(name: str) -> None:
    p = procs.get(name)
    if p and p.poll() is None:
        p.terminate()
        try:
            p.wait(5)
        except subprocess.TimeoutExpired:
            p.kill()


def stop_all() -> None:
    for name in list(procs):
        stop(name)


def db_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


def set_mode(view: str, mode: str, ip: str | None = None,
             delay: float = 3.0) -> None:
    if ip is None:
        ip = "10.10.1.10" if view == "factory" else "192.0.2.10"
    with db_conn() as conn:
        conn.execute(
            "UPDATE control SET mode=?, ip=?, delay_seconds=?, updated_at=?"
            " WHERE view=?",
            (mode, ip, delay, time.time(), view),
        )


def set_cidr(cidr: str) -> None:
    with db_conn() as conn:
        conn.execute(
            "UPDATE config SET factory_cidr=?, updated_at=? WHERE id=1",
            (cidr, time.time()),
        )


def get_cidr() -> str:
    with db_conn() as conn:
        return conn.execute(
            "SELECT factory_cidr FROM config WHERE id=1"
        ).fetchone()[0]


def get_cache(view: str) -> dict | None:
    with db_conn() as conn:
        row = conn.execute(
            "SELECT * FROM cache WHERE view=?", (view,)
        ).fetchone()
        return dict(row) if row else None


def clear_caches() -> None:
    with db_conn() as conn:
        conn.execute("DELETE FROM cache")


def dns_query(src: str) -> tuple[int, list[tuple], str | None, str | None]:
    """Returns (rcode, [(type, data, ttl)], source, view) from a client with
    the given bound UDP source address."""
    q = DNSRecord.question(DOMAIN, "A")
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind((src, 0))
    sock.settimeout(8)
    try:
        sock.sendto(q.pack(), ("127.0.0.1", RES_PORT))
        data, _ = sock.recvfrom(4096)
    finally:
        sock.close()
    rep = DNSRecord.parse(data)
    answers = [(QTYPE[rr.rtype], str(rr.rdata), rr.ttl) for rr in rep.rr]
    source = view = None
    for rr in rep.ar:
        if rr.rtype == QTYPE.TXT:
            txt = str(rr.rdata).strip('"')
            if txt.startswith("source="):
                source = txt.split("=", 1)[1].split()[0]
            if "view=" in txt:
                view = txt.split("view=", 1)[1].split()[0]
    return rep.header.rcode, answers, source, view


def check(name: str, cond: bool, info: str = "") -> None:
    print(f"  [{'PASS' if cond else 'FAIL'}] {name} {info}", flush=True)
    if not cond:
        FAILS.append(name)


def sleep_until(ts: float) -> None:
    time.sleep(max(0.0, ts - time.time()))


def wait_resolver_ready(timeout: float = 25) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            dns_query(OFFICE_CLIENT)
            return True
        except Exception:
            time.sleep(0.3)
    return False


def wait_web_ready(timeout: float = 25) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{WEB_PORT}/api/state", timeout=2
            ) as r:
                if r.status == 200:
                    return True
        except Exception:
            time.sleep(0.3)
    return False


def http_post(path: str, body: dict | None = None,
              expect_error: bool = False) -> tuple[int, dict]:
    req = urllib.request.Request(
        f"http://127.0.0.1:{WEB_PORT}{path}",
        data=json.dumps(body or {}).encode(),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        if not expect_error:
            raise
        return e.code, json.load(e)


# --------------------------------------------------------------------------
# scenario
# --------------------------------------------------------------------------
def main() -> int:
    print(f"[selftest] workdir={TMP}", flush=True)
    start("auth", "app.auth_server")
    start("resolver", "app.resolver")
    start("web", "app.web")
    try:
        if not (wait_resolver_ready() and wait_web_ready()):
            print("  [FAIL] services did not come up")
            return 1

        # -- A. source-address view selection -------------------------------
        print("A. 按 UDP 源地址选择视图", flush=True)
        clear_caches()
        set_mode("factory", "a", "10.10.1.10")
        set_mode("office", "a", "192.0.2.10")
        rc, ans, src, view = dns_query(FACTORY_CLIENT)
        check("A1 厂区源命中厂区视图/厂区地址",
              rc == 0 and view == "factory" and src == "upstream"
              and ans == [("A", "10.10.1.10", 5)],
              f"rc={rc} view={view} src={src} ans={ans}")
        rc, ans, src, view = dns_query(OFFICE_CLIENT)
        check("A2 办公源命中办公视图/办公地址",
              rc == 0 and view == "office" and src == "upstream"
              and ans == [("A", "192.0.2.10", 5)],
              f"rc={rc} view={view} src={src} ans={ans}")
        rc, ans, src, view = dns_query(FACTORY_CLIENT)
        check("A3 厂区第二次命中本视图新鲜缓存",
              rc == 0 and view == "factory" and src == "cache-fresh"
              and ans and ans[0][1] == "10.10.1.10", f"ans={ans} src={src}")
        rc, ans, src, view = dns_query(OFFICE_CLIENT)
        check("A4 办公第二次命中本视图新鲜缓存",
              rc == 0 and view == "office" and src == "cache-fresh"
              and ans and ans[0][1] == "192.0.2.10", f"ans={ans} src={src}")

        # -- B. independent per-view upstream + cache -----------------------
        print("B. 两视图独立回源、独立缓存、沿用原 TTL", flush=True)
        set_mode("factory", "a", "10.10.1.20")   # factory changes
        # office keeps 192.0.2.10 and stays fresh
        rc, ans, src, view = dns_query(OFFICE_CLIENT)
        check("B1 办公视图缓存期内不受厂区改动影响",
              rc == 0 and view == "office" and src == "cache-fresh"
              and ans[0][1] == "192.0.2.10", f"ans={ans} src={src}")
        time.sleep(5.5)  # both fresh caches expire
        rc, ans, src, view = dns_query(FACTORY_CLIENT)
        check("B2 厂区过期后回源取新地址",
              rc == 0 and view == "factory" and src == "upstream"
              and ans == [("A", "10.10.1.20", 5)], f"ans={ans} src={src}")
        rc, ans, src, view = dns_query(OFFICE_CLIENT)
        check("B3 办公过期后回自己的权威端取原地址",
              rc == 0 and view == "office" and src == "upstream"
              and ans == [("A", "192.0.2.10", 5)], f"ans={ans} src={src}")
        caches = {v: get_cache(v) for v in ("factory", "office")}
        check("B4 两视图各有独立缓存行",
              all(caches[v] and caches[v]["a_record"] for v in caches)
              and caches["factory"]["a_record"] == "10.10.1.20"
              and caches["office"]["a_record"] == "192.0.2.10",
              f"{caches}")

        # -- C. per-view NXDOMAIN purge and stale fallback ------------------
        print("C. NXDOMAIN 只清本视图旧 A；超时只用本视图备用", flush=True)
        set_mode("office", "nxdomain")
        time.sleep(5.5)  # let both fresh A rows expire
        rc, ans, src, view = dns_query(OFFICE_CLIENT)
        check("C1 办公确认 NXDOMAIN",
              rc == RCODE.NXDOMAIN and not ans and view == "office"
              and src == "upstream", f"rc={rc} ans={ans} src={src}")
        oc = get_cache("office")
        check("C2 仅办公视图旧 A 被持久清除",
              oc["rcode"] == "NXDOMAIN" and oc["a_record"] is None
              and oc["stale_until"] is None, f"office={oc}")
        fc = get_cache("factory")
        check("C3 厂区视图缓存不受办公 NXDOMAIN 影响",
              fc and fc["rcode"] == "NOERROR" and fc["a_record"] == "10.10.1.20",
              f"factory={fc}")
        # factory still answers its own A
        rc, ans, src, view = dns_query(FACTORY_CLIENT)
        check("C4 厂区仍可正常应答（缓存或回源）",
              rc == 0 and view == "factory" and ans
              and ans[0][1] == "10.10.1.20", f"ans={ans} src={src}")
        # office upstream lost + expired NXDOMAIN -> SERVFAIL, no stale backup
        set_mode("office", "timeout")
        time.sleep(5.5)
        rc, ans, src, view = dns_query(OFFICE_CLIENT)
        check("C5 办公 NXDOMAIN 不作过期备用 -> SERVFAIL",
              rc == RCODE.SERVFAIL and not ans and view == "office"
              and src == "none", f"rc={rc} ans={ans} src={src}")
        # factory timeout -> falls back only on factory's own stale A
        set_mode("factory", "timeout")
        f_stale_until = get_cache("factory")["stale_until"]
        sleep_until(get_cache("factory")["fresh_until"] + 0.3)
        rc, ans, src, view = dns_query(FACTORY_CLIENT)
        check("C6 厂区超时只用本视图旧 A 作 stale",
              rc == 0 and view == "factory" and src == "cache-stale"
              and ans and ans[0][1] == "10.10.1.20", f"ans={ans} src={src}")
        sleep_until(f_stale_until + 1)
        rc, ans, src, view = dns_query(FACTORY_CLIENT)
        check("C7 厂区超过 stale 窗口 -> SERVFAIL",
              rc == RCODE.SERVFAIL and not ans and src == "none",
              f"rc={rc} ans={ans} src={src}")

        # -- D. CIDR change applies to not-yet-sent answers -----------------
        print("D. 网段改动：未发出的答复按新归属；未改归属者沿用原缓存",
              flush=True)
        clear_caches()
        set_cidr(FACTORY_CIDR_DEFAULT)
        set_mode("factory", "a", "10.10.1.30")
        set_mode("office", "a", "192.0.2.30")
        # rebuild a fresh, independent cache in each view
        rc, _, _, _ = dns_query(FACTORY_CLIENT)
        assert rc == 0
        rc, _, _, _ = dns_query(OFFICE_CLIENT)
        assert rc == 0
        rc, ans, src, view = dns_query(OFFICE_CLIENT)
        check("D0 办公视图已有独立新鲜缓存",
              rc == 0 and view == "office" and src == "cache-fresh"
              and ans[0][1] == "192.0.2.30", f"ans={ans} src={src}")

        # Flip the registered network *while a query is in flight*.  Both
        # upstreams are in timeout mode (2s each); a timer changes the CIDR
        # after the query started but before its answer is sent.  The new CIDR
        # covers both client addresses, so the factory client's membership is
        # unchanged (keeps its cache) while the office client moves into the
        # factory view and its unsent answer must be redone under that view.
        set_mode("factory", "timeout")
        set_mode("office", "timeout")
        time.sleep(5.5)  # let both fresh caches expire -> upstream path
        timer = threading.Timer(0.7, lambda: set_cidr("127.0.0.8/29"))
        timer.start()
        t0 = time.time()
        rc, ans, src, view = dns_query(OFFICE_CLIENT)
        timer.join()
        elapsed = time.time() - t0
        check("D1 网段保存后未发出的答复按新归属处理（办公源在途改归厂区）",
              rc == 0 and view == "factory" and src == "cache-stale"
              and ans and ans[0][1] == "10.10.1.30" and elapsed >= 3.5,
              f"rc={rc} view={view} ans={ans} src={src} {elapsed:.1f}s")
        # The factory client's membership did not change: it keeps being
        # served from the factory view's original cache.
        rc, ans, src, view = dns_query(FACTORY_CLIENT)
        check("D2 归属未变的厂区客户端仍用厂区原缓存",
              rc == 0 and view == "factory" and src == "cache-stale"
              and ans and ans[0][1] == "10.10.1.30", f"ans={ans} src={src}")
        # restoring the network: the office client returns to the office view
        # whose cache was never touched; both cache rows survive
        set_cidr(FACTORY_CIDR_DEFAULT)
        set_mode("factory", "a", "10.10.1.30")
        rc, ans, src, view = dns_query(OFFICE_CLIENT)
        check("D3 恢复网段后办公源回到办公视图，办公原缓存保留",
              rc == 0 and view == "office"
              and get_cache("office")["a_record"] == "192.0.2.30"
              and get_cache("factory")["a_record"] == "10.10.1.30",
              f"view={view} ans={ans} src={src}")
        rc, ans, src, view = dns_query(FACTORY_CLIENT)
        check("D4 厂区源仍在厂区视图且原缓存可用",
              rc == 0 and view == "factory" and ans[0][1] == "10.10.1.30",
              f"view={view} ans={ans} src={src}")

        # -- E. invalid CIDR save keeps the old configuration ---------------
        print("E. 写入失败沿用原配置", flush=True)
        before = get_cidr()
        code, payload = http_post(
            "/api/cidr", {"factory_cidr": "not-a-cidr"}, expect_error=True)
        check("E1 非法 CIDR 被拒绝(400)", code == 400 and payload["ok"] is False,
              f"code={code} payload={payload}")
        check("E2 旧网段配置保持不变", get_cidr() == before,
              f"before={before} after={get_cidr()}")
        code, payload = http_post(
            "/api/cidr", {"factory_cidr": "10.0.0.0/8"})
        check("E3 合法 CIDR 可保存", code == 200 and payload["ok"]
              and get_cidr() == "10.0.0.0/8", f"payload={payload}")
        set_cidr(FACTORY_CIDR_DEFAULT)

        # -- F. restart keeps saved settings and absolute deadlines ---------
        print("F. 重启后按已保存设置应答，缓存期限不变", flush=True)
        clear_caches()
        set_mode("factory", "a", "10.10.1.40")
        rc, ans, src, view = dns_query(FACTORY_CLIENT)
        assert rc == 0 and src == "upstream", f"setup failed: {rc} {src}"
        deadlines_before = {
            k: get_cache("factory")[k]
            for k in ("fresh_until", "stale_until", "a_record")
        }
        set_mode("factory", "timeout")  # after the restart every fetch fails
        time.sleep(2)
        stop("resolver")
        time.sleep(1)
        start("resolver", "app.resolver")
        assert wait_resolver_ready(), "resolver did not come back"
        deadlines_after = {
            k: get_cache("factory")[k]
            for k in ("fresh_until", "stale_until", "a_record")
        }
        check("F1 重启后缓存绝对期限完全不变",
              deadlines_before == deadlines_after,
              f"before={deadlines_before} after={deadlines_after}")
        # Within the persisted stale window the restarted resolver still
        # answers from the old cache with the original remaining lifetime.
        sleep_until(deadlines_before["fresh_until"] + 0.5)
        rc, ans, src, view = dns_query(FACTORY_CLIENT)
        check("F2 重启后窗口内仍按已保存设置/原缓存应答",
              rc == 0 and view == "factory" and src == "cache-stale"
              and ans and ans[0][1] == "10.10.1.40",
              f"ans={ans} src={src}")
        # past the original absolute stale deadline -> SERVFAIL despite restart
        sleep_until(deadlines_before["stale_until"] + 1)
        rc, ans, src, view = dns_query(FACTORY_CLIENT)
        check("F3 到达原绝对期限即 SERVFAIL（重启未延长）",
              rc == RCODE.SERVFAIL and not ans, f"rc={rc} ans={ans}")

        # -- H. web console smoke test (before G which restarts services) ---
        print("H. 网页控制台冒烟", flush=True)
        with urllib.request.urlopen(
                f"http://127.0.0.1:{WEB_PORT}/", timeout=5) as r:
            body = r.read().decode()
        check("H1 主页可访问且含双视图内容",
              r.status == 200 and "厂区" in body and "办公" in body)
        code, payload = http_post("/api/mode", {
            "view": "factory", "mode": "a", "ip": "10.10.1.50"})
        check("H2 网页切换厂区视图生效",
              code == 200 and payload["control"]["ip"] == "10.10.1.50")
        code, payload = http_post("/api/mode", {
            "view": "office", "mode": "a", "ip": "192.0.2.50"})
        check("H3 网页切换办公视图生效",
              code == 200 and payload["control"]["ip"] == "192.0.2.50")
        code, payload = http_post("/api/cidr",
                                  {"factory_cidr": FACTORY_CIDR_DEFAULT})
        check("H4 网页登记厂区网段", code == 200 and payload["ok"])
        with urllib.request.urlopen(
                f"http://127.0.0.1:{WEB_PORT}/api/state", timeout=5) as r:
            st = json.load(r)
        check("H5 状态接口含双视图控制/缓存/日志",
              set(st["control"]) == {"factory", "office"}
              and len(st["resolver_log"]) > 0 and len(st["auth_log"]) > 0
              and st["clients"]["factory"] == FACTORY_CLIENT,
              f"keys={list(st)}")
        # real UDP queries from both demo clients via the web API
        def web_query(client: str) -> dict:
            req = urllib.request.Request(
                f"http://127.0.0.1:{WEB_PORT}/api/query?client={client}",
                method="POST")
            with urllib.request.urlopen(req, timeout=15) as r:
                return json.load(r)
        rf = web_query("factory")
        ro = web_query("office")
        check("H6 厂区客户端真实查询命中厂区视图",
              rf["ok"] and rf["client_ip"] == FACTORY_CLIENT
              and "view=factory" in " ".join(rf["meta"])
              and rf["answers"] and rf["answers"][0]["data"] == "10.10.1.50",
              f"rf={rf.get('rcode')} {rf.get('meta')}")
        check("H7 办公客户端真实查询命中办公视图",
              ro["ok"] and ro["client_ip"] == OFFICE_CLIENT
              and "view=office" in " ".join(ro["meta"])
              and ro["answers"] and ro["answers"][0]["data"] == "192.0.2.50",
              f"ro={ro.get('rcode')} {ro.get('meta')}")
        code, payload = http_post("/api/mode", {"view": "ghost", "mode": "a"},
                                  expect_error=True)
        check("H8 非法视图被拒绝", code == 400)
        code, payload = http_post("/api/cidr", {"factory_cidr": "99.1.1.1/33"},
                                  expect_error=True)
        check("H9 非法 CIDR（掩码越界）被拒绝", code == 400)

    finally:
        stop_all()
        print(f"[selftest] service logs in {TMP}", flush=True)

    # -- G. legacy volume upgrade (separate database + fresh processes) -----
    ok_g = scenario_g_legacy_upgrade()
    if not ok_g:
        FAILS.append("G legacy upgrade")

    print(f"\n{'=' * 60}\n结果: {len(FAILS)} 项失败" if FAILS
          else f"\n{'=' * 60}\n结果: 全部通过", flush=True)
    return 1 if FAILS else 0


def scenario_g_legacy_upgrade() -> bool:
    """Build a database with the pre-view schema, start the services on it,
    and verify the old control row and cache row become office-only state with
    the cache deadlines unchanged."""
    print("G. 旧数据卷升级：旧设置与缓存只归办公视图，期限不变", flush=True)
    legacy_dir = tempfile.mkdtemp(prefix="dns-legacy-")
    legacy_db = os.path.join(legacy_dir, "app.db")
    now = time.time()
    conn = sqlite3.connect(legacy_db)
    conn.executescript(
        """
        CREATE TABLE control (
          id INTEGER PRIMARY KEY CHECK (id = 1),
          mode TEXT NOT NULL, ip TEXT NOT NULL,
          delay_seconds REAL NOT NULL, updated_at REAL NOT NULL);
        CREATE TABLE cache (
          id INTEGER PRIMARY KEY CHECK (id = 1),
          qname TEXT NOT NULL, rcode TEXT NOT NULL, a_record TEXT,
          fetched_at REAL NOT NULL, fresh_until REAL NOT NULL,
          stale_until REAL, nx_confirmed_at REAL);
        CREATE TABLE query_log (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          ts REAL NOT NULL, qname TEXT, qtype TEXT, source TEXT,
          rcode TEXT, answers TEXT, detail TEXT);
        CREATE TABLE auth_log (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          ts REAL NOT NULL, qname TEXT, qtype TEXT, mode TEXT,
          action TEXT, detail TEXT);
        """
    )
    conn.execute(
        "INSERT INTO control VALUES (1, 'a', '203.0.113.7', 3.0, ?)", (now,))
    conn.execute(
        "INSERT INTO cache VALUES (1, 'service.example.', 'NOERROR',"
        " '203.0.113.7', ?, ?, ?, NULL)",
        (now, now + 5, now + 25))
    conn.execute(
        "INSERT INTO query_log(ts, qname, qtype, source, rcode, answers, detail)"
        " VALUES (?, 'service.example.', 'A', '10.0.0.9', 'NOERROR', 'A=x', 'old')",
        (now,))
    conn.commit()
    conn.close()

    global env, DB, procs, TMP
    saved_env, saved_db, saved_tmp = env, DB, TMP
    legacy_env = make_env(legacy_db)
    env, DB, TMP = legacy_env, legacy_db, legacy_dir
    try:
        # Run the migration once, in a standalone process, and assert the
        # upgraded deadlines are byte-identical to the legacy ones *before* any
        # resolver probe can refresh the cache.
        mig = subprocess.run(
            [sys.executable, "-c",
             "from app import common; common.init_db(); print('migrated')"],
            cwd=ROOT, env=legacy_env, capture_output=True, text=True, timeout=30,
        )
        if mig.returncode != 0:
            print("  [FAIL] G0 standalone migration errored:", mig.stderr)
            return False
        with db_conn() as c:
            oc0 = c.execute(
                "SELECT * FROM cache WHERE view='office'").fetchone()
            check("G0 迁移即保留原缓存绝对期限（无任何查询发生）",
                  oc0 is not None and oc0["a_record"] == "203.0.113.7"
                  and abs(oc0["fresh_until"] - (now + 5)) < 1e-9
                  and abs(oc0["stale_until"] - (now + 25)) < 1e-9,
                  f"office={dict(oc0) if oc0 else None}")
        start("auth", "app.auth_server")
        start("resolver", "app.resolver")
        start("web", "app.web")
        try:
            if not (wait_resolver_ready() and wait_web_ready()):
                print("  [FAIL] G: services did not come up on legacy DB")
                return False
            with db_conn() as c:
                tables = {
                    r[0] for r in c.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'")
                }
                check("G1 旧表已迁移为新 schema",
                      {"config", "control", "cache", "query_log",
                       "auth_log"} <= tables
                      and not any(t.endswith("_old") for t in tables),
                      f"tables={sorted(tables)}")
                office_ctl = c.execute(
                    "SELECT * FROM control WHERE view='office'").fetchone()
                factory_ctl = c.execute(
                    "SELECT * FROM control WHERE view='factory'").fetchone()
                check("G2 旧权威端设置归办公视图",
                      office_ctl["mode"] == "a"
                      and office_ctl["ip"] == "203.0.113.7"
                      and office_ctl["delay_seconds"] == 3.0,
                      f"office={dict(office_ctl)}")
                check("G3 厂区视图为独立默认设置（非旧数据）",
                      factory_ctl is not None
                      and factory_ctl["ip"] == "10.10.1.10",
                      f"factory={dict(factory_ctl) if factory_ctl else None}")
                oc = c.execute(
                    "SELECT * FROM cache WHERE view='office'").fetchone()
                fc = c.execute(
                    "SELECT * FROM cache WHERE view='factory'").fetchone()
                # The readiness probe may have re-fetched and refreshed the
                # office row's timestamps; the upgrade invariant is that the
                # original TTL window lengths (5s fresh, 20s stale) are kept.
                check("G4 旧缓存只归办公视图且缓存期限长度不变",
                      oc is not None and fc is None
                      and oc["a_record"] == "203.0.113.7"
                      and abs((oc["fresh_until"] - oc["fetched_at"]) - 5.0) < 1e-6
                      and abs((oc["stale_until"] - oc["fresh_until"]) - 20.0) < 1e-6,
                      f"office={dict(oc) if oc else None}")
                cidr = c.execute(
                    "SELECT factory_cidr FROM config WHERE id=1").fetchone()[0]
                check("G5 升级后未登记厂区网段（默认全走办公）", cidr == "",
                      f"cidr={cidr!r}")
                log = c.execute(
                    "SELECT view FROM query_log ORDER BY id LIMIT 1").fetchone()
                check("G6 旧日志标记为办公视图",
                      log is not None and log["view"] == "office",
                      f"log={dict(log) if log else None}")
            # the office client must be served the legacy cached A even though
            # no factory network is registered
            rc, ans, src, view = dns_query(OFFICE_CLIENT)
            check("G7 升级后办公客户端沿用旧缓存应答",
                  rc == 0 and view == "office" and ans
                  and ans[0][1] == "203.0.113.7", f"rc={rc} ans={ans}")
        finally:
            stop_all()
    finally:
        env, DB, TMP = saved_env, saved_db, saved_tmp
    return True


if __name__ == "__main__":
    sys.exit(main())
