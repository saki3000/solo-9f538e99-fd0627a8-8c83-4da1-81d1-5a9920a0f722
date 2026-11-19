"""FastAPI split-horizon operations console.

Serves a single-page console that can
  * register one factory IPv4 CIDR (the only thing that decides which view a
    client belongs to: resolver view selection is by UDP source address),
  * switch each view's authoritative-endpoint behaviour independently
    (A record / NXDOMAIN / delayed A / timeout), with its own A address and
    delay,
  * fire real UDP A queries at the resolver from two local demo clients that
    use distinct source addresses, and show the view that was hit, the actual
    reply and where it came from (upstream / cache-fresh / cache-stale / none),
  * show both views' resolver cache state (with live countdowns) and the query
    logs of both the resolver and the authoritative endpoint.

Invalid input is rejected before anything is written, so a failed save always
leaves the previously saved configuration in force.
"""
from __future__ import annotations

import ipaddress
import socket
import time

import uvicorn
from dnslib import QTYPE, RCODE, DNSRecord
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from . import common

app = FastAPI(title="DNS split-horizon console")

PAGE = """<!doctype html>
<html lang="zh">
<head>
<meta charset="utf-8">
<title>DNS 双视图值班控制台</title>
<style>
  body { font-family: system-ui, sans-serif; margin: 2rem; background:#f6f7f9; color:#222; }
  h1 { font-size: 1.3rem; }
  section { background:#fff; border:1px solid #ddd; border-radius:8px;
            padding:1rem 1.2rem; margin-bottom:1rem; }
  h2 { font-size:1rem; margin-top:0; }
  h3 { font-size:.92rem; margin:.6rem 0 .3rem; }
  label { margin-right:1rem; cursor:pointer; }
  input[type=text] { width:9rem; }
  input[type=number] { width:5rem; }
  button { padding:.35rem 1rem; cursor:pointer; }
  table { border-collapse:collapse; width:100%; font-size:.82rem; }
  th, td { border:1px solid #e2e2e2; padding:.25rem .5rem; text-align:left; }
  th { background:#f0f1f4; }
  pre { background:#0d1420; color:#cfe3ff; padding:.7rem; border-radius:6px;
        overflow:auto; font-size:.78rem; }
  .pill { display:inline-block; padding:.1rem .55rem; border-radius:1rem;
          background:#e8ecf3; font-size:.8rem; margin-right:.4rem; }
  .factory { background:#e3f0e3; } .office { background:#e7edf8; }
  .ok { color:#0a7a2f; } .bad { color:#b00020; } .muted { color:#777; }
  #qresult b { font-size:1.05rem; }
</style>
</head>
<body>
<h1>DNS 双视图值班控制台 — <code id="dom">…</code></h1>
<p class="muted" id="params"></p>

<section>
  <h2>1. 厂区网段登记（按 UDP 源地址选视图）</h2>
  <p>
    厂区 IPv4 CIDR：<input type="text" id="cidr" placeholder="例如 10.20.0.0/16">
    <button onclick="applyCidr()">保存网段</button>
    <span id="cidrmsg"></span>
  </p>
  <p class="muted">源地址命中该网段的客户端走<b>厂区视图</b>，其余客户端（含办公网）走<b>办公视图</b>。
  网段改动保存后，尚未发出的答复立即按新归属处理。</p>
</section>

<section>
  <h2>2. 两个视图的权威端设置（各自独立）</h2>
  <div id="viewforms"></div>
</section>

<section>
  <h2>3. 两台本地示例客户端发起真实 UDP A 查询</h2>
  <p>
    <button onclick="doQuery('factory')">厂区客户端查询（源 <span id="fc0"></span>）</button>
    <button onclick="doQuery('office')">办公客户端查询（源 <span id="oc0"></span>）</button>
    <button onclick="doQuery('both')">同时查询两台</button>
    <span id="qmsg"></span>
  </p>
  <div id="qresult"></div>
  <pre id="qraw" style="display:none"></pre>
</section>

<section>
  <h2>4. 各视图解析器缓存状态</h2>
  <div id="cache">…</div>
</section>

<section>
  <h2>5. 解析器查询日志（最近 15 条）</h2>
  <table id="rlog"><thead><tr>
    <th>时间</th><th>视图</th><th>名称</th><th>类型</th><th>源地址</th>
    <th>来源</th><th>RCODE</th><th>答复</th><th>说明</th>
  </tr></thead><tbody></tbody></table>
</section>

<section>
  <h2>6. 权威端接收日志（最近 15 条）</h2>
  <table id="alog"><thead><tr>
    <th>时间</th><th>视图</th><th>名称</th><th>类型</th><th>模式</th><th>动作</th><th>说明</th>
  </tr></thead><tbody></tbody></table>
</section>

<script>
let serverOffset = 0;  // server_now - client_now
const VIEW_LABEL = {factory: '厂区', office: '办公'};

function fmtTs(ts) {
  return new Date((ts) * 1000).toLocaleTimeString();
}
function countdown(ts) {
  const left = ts - (Date.now() / 1000 + serverOffset);
  if (left <= 0) return '<span class="bad">已过期</span>';
  return '<span class="ok">剩 ' + left.toFixed(1) + 's</span>';
}
function esc(s) {
  return String(s ?? '').replace(/[&<>"]/g, c =>
    ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
}

async function refresh() {
  try {
    const s = await (await fetch('/api/state')).json();
    serverOffset = s.now - Date.now() / 1000;
    document.getElementById('dom').textContent = s.domain;
    document.getElementById('params').textContent =
      `成功答复 TTL=${s.params.fresh_ttl}s · 过期后旧 A 最多沿用 ${s.params.stale_window}s` +
      ` · 上游超时 ${s.params.upstream_timeout}s · 厂区客户端源=${s.clients.factory}` +
      ` · 办公客户端源=${s.clients.office}`;
    document.getElementById('fc0').textContent = s.clients.factory;
    document.getElementById('oc0').textContent = s.clients.office;
    if (document.activeElement.id !== 'cidr')
      document.getElementById('cidr').value = s.factory_cidr || '';

    const vf = document.getElementById('viewforms');
    vf.innerHTML = ['factory', 'office'].map(v => {
      const c = s.control[v] || {};
      return `<div class="pill ${v}"><b>${VIEW_LABEL[v]}视图</b></div>
      <label><input type="radio" name="mode_${v}" value="a" ${c.mode==='a'?'checked':''}> A 记录</label>
      <label><input type="radio" name="mode_${v}" value="nxdomain" ${c.mode==='nxdomain'?'checked':''}> NXDOMAIN</label>
      <label><input type="radio" name="mode_${v}" value="delay" ${c.mode==='delay'?'checked':''}> 延迟应答</label>
      <label><input type="radio" name="mode_${v}" value="timeout" ${c.mode==='timeout'?'checked':''}> 超时</label>
      <p>A 记录 IP：<input type="text" id="ip_${v}" value="${esc(c.ip)}">
       延迟秒数：<input type="number" id="delay_${v}" value="${c.delay_seconds}" min="0" step="0.5">
       <button onclick="applyMode('${v}')">应用${VIEW_LABEL[v]}设置</button>
       <span id="modemsg_${v}"></span></p>`;
    }).join('<hr style="border:none;border-top:1px solid #eee">');

    const caches = s.cache || {};
    document.getElementById('cache').innerHTML = ['factory', 'office'].map(v => {
      const k = caches[v];
      const head = `<p><span class="pill ${v}"><b>${VIEW_LABEL[v]}视图</b></span>`;
      if (!k) return head + '<span class="muted">（缓存为空）</span></p>';
      return head +
        `<span class="pill">rcode=${k.rcode}</span>` +
        (k.a_record ? `<span class="pill">A=${k.a_record}</span>`
                    : '<span class="pill">无 A 记录</span>') +
        `<span class="pill">fresh: ${countdown(k.fresh_until)}</span>` +
        (k.stale_until ? `<span class="pill">stale: ${countdown(k.stale_until)}</span>`
                       : '<span class="pill">无 stale 备用</span>') +
        (k.nx_confirmed_at ? `<span class="pill">NXDOMAIN 确认于 ${fmtTs(k.nx_confirmed_at)}</span>` : '') +
        '</p>';
    }).join('');

    fillLog('rlog', s.resolver_log, r =>
      [fmtTs(r.ts), VIEW_LABEL[r.view] || r.view, r.qname, r.qtype, r.source_ip,
       r.source, r.rcode, r.answers, r.detail]);
    fillLog('alog', s.auth_log, r =>
      [fmtTs(r.ts), VIEW_LABEL[r.view] || r.view, r.qname, r.qtype, r.mode, r.action, r.detail]);
  } catch (e) { console.log(e); }
}

function fillLog(id, rows, cols) {
  const tb = document.querySelector('#' + id + ' tbody');
  tb.innerHTML = rows.map(r =>
    '<tr>' + cols(r).map(x => `<td>${esc(x)}</td>`).join('') + '</tr>').join('');
}

async function applyCidr() {
  const body = { factory_cidr: document.getElementById('cidr').value };
  const r = await (await fetch('/api/cidr', { method: 'POST',
    headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body) })).json();
  document.getElementById('cidrmsg').textContent =
    r.ok ? ' ✔ 已保存' : ' ✘ ' + r.error;
  refresh();
}

async function applyMode(view) {
  const mode = document.querySelector(`input[name=mode_${view}]:checked`).value;
  const body = { view, mode,
    ip: document.getElementById('ip_' + view).value,
    delay_seconds: parseFloat(document.getElementById('delay_' + view).value) };
  const r = await (await fetch('/api/mode', { method: 'POST',
    headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body) })).json();
  document.getElementById('modemsg_' + view).textContent =
    r.ok ? ' ✔ 已切换' : ' ✘ ' + r.error;
  refresh();
}

function renderResult(r) {
  if (!r.ok) return `<p><b class="bad">${esc(r.client_label)}查询失败：${esc(r.error)}</b></p>`;
  const ans = r.answers.length
    ? r.answers.map(a => `${a.type} ${a.data} <span class="muted">TTL=${a.ttl}s</span>`).join('，')
    : '（无应答记录）';
  const viewHit = (r.meta.find(t => t.startsWith('view=')) || 'view=?').split('=')[1];
  return `<p><b>${esc(r.client_label)}（源 ${esc(r.client_ip)}）</b> → ` +
    `<b>${r.rcode}</b> &nbsp; ${ans} &nbsp; ` +
    `<span class="pill ${viewHit}">命中视图：${VIEW_LABEL[viewHit] || viewHit}（${viewHit}）</span>` +
    `<span class="pill">来源：${r.source}</span> ` +
    `<span class="muted">${r.elapsed_ms}ms · ${esc(r.meta.join(' '))}</span></p>`;
}

async function doQuery(which) {
  document.getElementById('qmsg').textContent = ' 查询中…';
  const clients = which === 'both' ? ['factory', 'office'] : [which];
  const results = [];
  for (const v of clients) {
    const r = await (await fetch('/api/query?client=' + v, {method: 'POST'})).json();
    r.client_label = VIEW_LABEL[v] + '客户端';
    results.push(r);
  }
  document.getElementById('qmsg').textContent = '';
  document.getElementById('qresult').innerHTML = results.map(renderResult).join('');
  const raw = document.getElementById('qraw');
  raw.style.display = 'block';
  raw.textContent = results.map(r => r.raw || r.error).join('\\n\\n');
  refresh();
}

setInterval(refresh, 2000);
refresh();
</script>
</body>
</html>
"""


class CidrIn(BaseModel):
    factory_cidr: str


class ModeIn(BaseModel):
    view: str
    mode: str
    ip: str | None = None
    delay_seconds: float | None = None


def _client_ip(client: str) -> str:
    if client == common.FACTORY:
        return common.FACTORY_CLIENT
    if client == common.OFFICE:
        return common.OFFICE_CLIENT
    raise ValueError(f"unknown client {client!r}")


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return PAGE


@app.get("/api/state")
def state() -> dict:
    return {
        "now": time.time(),
        "domain": common.FQDN,
        "params": {
            "fresh_ttl": common.FRESH_TTL,
            "stale_window": common.STALE_WINDOW,
            "upstream_timeout": common.UPSTREAM_TIMEOUT,
        },
        "factory_cidr": common.get_factory_cidr(),
        "clients": {
            common.FACTORY: common.FACTORY_CLIENT,
            common.OFFICE: common.OFFICE_CLIENT,
        },
        "control": common.get_all_controls(),
        "cache": common.get_all_caches(),
        "resolver_log": common.recent("query_log"),
        "auth_log": common.recent("auth_log"),
    }


@app.post("/api/cidr")
def set_cidr(payload: CidrIn):
    # Validation happens inside set_factory_cidr before any write, so a bad
    # CIDR always leaves the saved configuration untouched.
    try:
        common.set_factory_cidr(payload.factory_cidr)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, 400)
    except Exception as exc:  # noqa: BLE001 - surface persistence failures
        return JSONResponse(
            {"ok": False, "error": f"persistence failed, old config kept: {exc}"},
            500,
        )
    return {"ok": True, "factory_cidr": common.get_factory_cidr()}


@app.post("/api/mode")
def set_mode(m: ModeIn):
    if m.view not in common.VIEWS:
        return JSONResponse(
            {"ok": False, "error": f"unknown view {m.view!r}"}, 400
        )
    if m.mode not in ("a", "nxdomain", "delay", "timeout"):
        return JSONResponse({"ok": False, "error": f"unknown mode {m.mode!r}"}, 400)
    cur = common.get_control(m.view) or {
        "ip": common.DEFAULT_IP_OFFICE, "delay_seconds": common.DEFAULT_DELAY
    }
    ip = m.ip if m.ip is not None else cur["ip"]
    delay = m.delay_seconds if m.delay_seconds is not None else cur["delay_seconds"]
    try:
        ipaddress.IPv4Address(ip)
    except ValueError:
        return JSONResponse({"ok": False, "error": f"bad IPv4 address {ip!r}"}, 400)
    if not (0 <= float(delay) <= 60):
        return JSONResponse({"ok": False, "error": "delay must be 0..60s"}, 400)
    try:
        common.set_control(m.view, m.mode, ip, float(delay))
    except Exception as exc:  # noqa: BLE001 - surface persistence failures
        return JSONResponse(
            {"ok": False, "error": f"persistence failed, old config kept: {exc}"},
            500,
        )
    return {"ok": True, "control": common.get_control(m.view)}


@app.post("/api/query")
def do_query(client: str = common.OFFICE) -> dict:
    """Fire a real UDP A query at the resolver from a demo client's fixed
    source address and report the actual reply, the hit view and its source."""
    try:
        src_ip = _client_ip(client)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, 400)
    query = DNSRecord.question(common.FQDN, "A")
    t0 = time.time()
    try:
        # Bind the query socket to the demo client's address: the resolver
        # chooses the view from this UDP source address.
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind((src_ip, 0))
        sock.settimeout(common.UPSTREAM_TIMEOUT + 6)
        try:
            sock.sendto(query.pack(), (common.RESOLVER_HOST, common.RESOLVER_PORT))
            data, _addr = sock.recvfrom(4096)
        finally:
            sock.close()
        rep = DNSRecord.parse(data)
    except Exception as exc:  # noqa: BLE001 - report any transport failure
        return {"ok": False, "client": client, "client_ip": src_ip,
                "error": f"{type(exc).__name__}: {exc}"}
    answers = [
        {"name": str(rr.rname), "type": QTYPE[rr.rtype], "data": str(rr.rdata),
         "ttl": rr.ttl}
        for rr in rep.rr
    ]
    txts = [str(rr.rdata).strip('"') for rr in rep.ar if rr.rtype == QTYPE.TXT]
    source = next(
        (t.split("=", 1)[1].split()[0] for t in txts if t.startswith("source=")),
        "unknown",
    )
    return {
        "ok": True,
        "client": client,
        "client_ip": src_ip,
        "rcode": RCODE[rep.header.rcode],
        "answers": answers,
        "source": source,
        "meta": txts,
        "elapsed_ms": int((time.time() - t0) * 1000),
        "raw": str(rep),
    }


def main() -> None:
    common.init_db()
    uvicorn.run(app, host="0.0.0.0", port=common.WEB_PORT, log_level="warning")


if __name__ == "__main__":
    main()
