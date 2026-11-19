"""Local split-horizon authoritative endpoint for the fixed domain.

One process, two UDP sockets -- one per view:

  factory view listens on AUTH_PORT_FACTORY and reads the ``factory`` control row
  office  view listens on AUTH_PORT_OFFICE  and reads the ``office``  control row

The two views are fully independent: switching the office view to NXDOMAIN has
no effect on factory answers.  Per-view behaviour is switched at runtime from
the web console via the shared control table (read on every query, so changes
take effect immediately):

  a        -- answer the view's configured A record (TTL = FRESH_TTL)
  nxdomain -- answer NXDOMAIN
  delay    -- answer the A record only after `delay_seconds` (longer than the
              resolver's upstream timeout, to exercise late-answer handling)
  timeout  -- never answer (simulates the authoritative endpoint being lost)

Every received query is logged to auth_log (with its view) so the console can
show what each upstream actually saw and did.
"""
from __future__ import annotations

import socket
import threading
import time
import traceback

from dnslib import A, QTYPE, RCODE, RR, DNSRecord

from . import common


def handle(view: str, data: bytes, addr, sock: socket.socket) -> None:
    qname = qtype = "?"
    mode = "?"
    try:
        query = DNSRecord.parse(data)
        qname = str(query.q.qname)
        qtype = QTYPE[query.q.qtype]
        ctl = common.get_control(view) or {
            "mode": "a",
            "ip": common.DEFAULT_IP_FACTORY if view == common.FACTORY
            else common.DEFAULT_IP_OFFICE,
            "delay_seconds": common.DEFAULT_DELAY,
        }
        mode = ctl["mode"]

        in_scope = (
            str(query.q.qname).rstrip(".").lower() == common.FIXED_DOMAIN.lower()
            and query.q.qtype in (QTYPE.A, QTYPE.ANY)
        )
        if not in_scope:
            rep = query.reply()
            rep.header.rcode = RCODE.NXDOMAIN
            sock.sendto(rep.pack(), addr)
            common.log_auth(view, qname, qtype, mode, "nxdomain",
                            "out-of-scope name/qtype")
            return

        if mode == "timeout":
            common.log_auth(view, qname, qtype, mode, "dropped",
                            "simulating lost authoritative endpoint")
            return  # no answer at all -> the resolver's upstream times out

        if mode == "delay":
            time.sleep(max(0.0, float(ctl["delay_seconds"])))

        if mode == "nxdomain":
            rep = query.reply()
            rep.header.rcode = RCODE.NXDOMAIN
            sock.sendto(rep.pack(), addr)
            common.log_auth(view, qname, qtype, mode, "nxdomain",
                            "confirmed negative")
            return

        # modes "a" and "delay": answer this view's configured A record
        rep = query.reply()
        rep.add_answer(
            RR(common.FQDN, QTYPE.A, rdata=A(ctl["ip"]), ttl=int(common.FRESH_TTL))
        )
        sock.sendto(rep.pack(), addr)
        suffix = f" after {ctl['delay_seconds']}s delay" if mode == "delay" else ""
        common.log_auth(view, qname, qtype, mode, "answered",
                        f"A={ctl['ip']}{suffix}")
    except Exception:
        common.log_auth(view, qname, qtype, mode, "error",
                        traceback.format_exc(limit=3))


def _serve(view: str, port: int) -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("0.0.0.0", port))
    print(
        f"[auth] {view} view authoritative for {common.FQDN} on udp/{port}",
        flush=True,
    )
    while True:
        data, addr = sock.recvfrom(4096)
        threading.Thread(
            target=handle, args=(view, data, addr, sock), daemon=True
        ).start()


def main() -> None:
    common.init_db()
    threading.Thread(
        target=_serve, args=(common.FACTORY, common.AUTH_PORT_FACTORY),
        daemon=True,
    ).start()
    _serve(common.OFFICE, common.AUTH_PORT_OFFICE)


if __name__ == "__main__":
    main()
