# DNS 双视图值班解析系统（split-horizon + serve-stale 演练）

同一名称 `service.example` 在厂区与办公网解析到不同地址：解析器**只按客户端
UDP 源地址**选择视图——源地址命中已登记的厂区 IPv4 CIDR 才走厂区视图，其余
（含办公网）一律走办公视图。两个视图各自回源、各自缓存，互不影响。

## 组成

| 服务 | 模块 | 端口 | 说明 |
|---|---|---|---|
| `auth` | `app.auth_server` | UDP 5354（厂区）/ 5355（办公） | 本地权威端，一进程两 socket，每视图独立行为 |
| `resolver` | `app.resolver` | UDP 5353 | 按源地址选视图的缓存/serve-stale 解析器 |
| `web` | `app.web` | HTTP 8000 | FastAPI 操作网页（登记 CIDR、两视图设置、双客户端真实查询） |

三者通过共享卷上的 SQLite（WAL 模式）协作：

- `config` 表：登记的厂区 CIDR（解析器**每次查询都重读**）；
- `control` 表：每视图的权威端模式 / A 地址 / 延迟；
- `cache` 表：每视图独立的解析器缓存（**绝对 epoch 时间戳**）；
- `query_log` / `auth_log`：带视图标记的双方日志。

## 运行

```bash
docker compose up --build
# 网页:  http://localhost:8000
# 查询:  dig @127.0.0.1 -p 5353 service.example A
```

compose 建两张网桥给网页控制台两个不同的源地址：

- `factory_net` 172.31.10.0/24：厂区客户端 172.31.10.10（在登记的厂区 CIDR 内）
- `office_net` 172.31.20.0/24：办公客户端 172.31.20.10（在厂区 CIDR 外）

网页上的"厂区/办公客户端查询"分别绑定这两个源地址发真实 UDP A 查询，并展示
**命中的视图、答复记录、来源（upstream/cache-fresh/cache-stale/none）**；来源与
视图由解析器在 additional 段 TXT `_src.service.example`
（`source=... view=...`）中带回。

无 Docker 的本地运行（等价三进程，用两个 127.x 环回地址模拟两台客户端）：

```bash
pip install -r requirements.txt
DB_PATH=/tmp/dns/app.db AUTH_PORT_FACTORY=15354 AUTH_PORT_OFFICE=15355 \
  python -m app.auth_server &
DB_PATH=/tmp/dns/app.db RESOLVER_PORT=15353 AUTH_HOST=127.0.0.1 \
  AUTH_PORT_FACTORY=15354 AUTH_PORT_OFFICE=15355 python -m app.resolver &
DB_PATH=/tmp/dns/app.db RESOLVER_HOST=127.0.0.1 RESOLVER_PORT=15353 \
  WEB_PORT=8000 FACTORY_CLIENT=127.0.0.11 OFFICE_CLIENT=127.0.0.12 \
  DEFAULT_FACTORY_CIDR=127.0.0.11/32 python -m app.web &
```

自测（自动拉起三进程并另起一套旧库验证升级，约 80 秒）：

```bash
python tests/selftest.py
```

## 语义（默认值，可用环境变量调整）

- 视图选择：源地址 ∈ 登记的厂区 IPv4 CIDR → 厂区视图；否则办公视图。CIDR 留空
  表示未登记厂区网段，全部走办公视图。
- 两视图**各自独立回源与缓存**，规则一致：
  - 成功答复 TTL = **5 秒**（`FRESH_TTL`），缓存命中时 TTL 倒数；
  - 过期后向**本视图**权威端重新回源；上游超时（`UPSTREAM_TIMEOUT`=2s）时
    **只**允许沿用本视图旧 A 最多 **20 秒**（`STALE_WINDOW`），超过即 **SERVFAIL**；
  - **NXDOMAIN 只作 5 秒新鲜缓存，绝不作过期备用**；
  - 确认 NXDOMAIN 时**立即持久清除本视图旧 A**，另一视图缓存不受影响；
  - 每次回源用**独立 socket + 随机事务 ID + 问题匹配**，超时后迟到的旧答复无人
    接收，无法复活旧记录；
  - 缓存期限以绝对 epoch 存于 SQLite，**重启不延长旧 A 的有效期**。
- **网段改动即时生效**：解析器在发出答复前会按最新 CIDR 重新判定视图。若查询在途
  （如等待上游超时）时网段被改、客户端归属变化，则按新视图重做整次解析；归属未变
  的客户端继续使用原视图缓存。改动 CIDR 不清空任何缓存。
- **写入失败沿用原配置**：CIDR / 模式参数先校验后落库，非法输入返回 400 且不写库；
  持久化异常返回 500，已保存设置保持不变。
- **重启**后按已保存的 CIDR / 两视图设置应答，缓存按原绝对期限继续倒数。

## 旧数据卷升级

检测到旧版单视图 schema（`control`/`cache` 单行、无 `view` 列）时自动迁移：

- 旧 `control` 设置与旧 `cache` 行**只归办公视图**，厂区视图取独立默认值；
- 旧日志行标记为 `office`；
- 缓存的 `fetched_at/fresh_until/stale_until` 原样复制，**缓存期限不变**；
- 升级后厂区 CIDR 留空（未登记），默认全部走办公视图。

迁移用文件锁串行化，三个进程并发启动时只有一个进程执行升级，其余进程在锁后看到
新 schema 直接使用。

## 网页可做的事

1. 登记/修改一个厂区 IPv4 CIDR（非法 CIDR 会被拒绝且保留旧值）；
2. 分别设置两个视图权威端的模式 `a`（可改 A 地址）/ `nxdomain` / `delay`
   （延迟应答，默认 3s > 上游超时，用于演练迟到答复）/ `timeout`（不应答）；
3. 从两台本地示例客户端（不同源地址）发起真实 UDP A 查询，显示命中视图、答复与来源；
4. 查看两视图缓存倒计时与双方带视图标记的日志。

固定域名默认 `service.example`（`FIXED_DOMAIN` 可改）。解析器只服务该域名，其余名称
REFUSED，非 A 查询返回 NODATA。

## 文件

```
app/common.py       配置 + 视图选择 + SQLite 状态面（含旧库迁移）
app/auth_server.py  双端口可控权威端（每视图独立 control 行）
app/resolver.py     按源地址选视图的缓存/serve-stale 解析器
app/web.py          FastAPI 双视图操作网页（CIDR 登记 + 双客户端真实查询）
tests/selftest.py   端到端自测（A–H 场景，含旧卷升级）
Dockerfile / docker-compose.yml / requirements.txt
```
