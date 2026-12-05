# 园区打印代理 · DNS A 记录查询服务（FastAPI + dnslib）

面向园区打印代理场景的 A 记录查询系统：一个 **FastAPI 查询接口** + 一个可**延迟应答、可撤销域名**的本地 **dnslib UDP 权威端**。实现 TTL 缓存、按调用独立计时的最长等候时间、超时后 30 秒内过期地址回退、超时后晚到有效回包仍刷新缓存、NXDOMAIN 清缓存，以及**撤名纪元围栏**（撤名确认前发出、晚到的旧地址既不返回也不入缓存）。撤名按 `revocation_id` **幂等**（同一次撤名只生效一次，权威回执丢失时管理应答仍会清原地址），并按 **listing 代** 限定清除范围，因此**重上架后迟到的确认不会清掉仍在 TTL 内的新地址**，**再次撤名照常生效**；同名管理操作短暂串行，其他域名不受影响。

---

## 1. 需求与实现对照

| 需求 | 实现位置 | 状态 |
|---|---|---|
| FastAPI + dnslib 查询接口，请求可给“最长等候时间” | `app/proxy/main.py`（`POST /v1/query`、`GET /v1/a/{domain}?timeout=`）；`app/proxy/resolver.py` 用 `asyncio.wait_for(shield(...), timeout)` 按调用计时 | ✅ 实测 |
| 本地 UDP 权威端，能延迟应答 | `app/auth_dns/server.py` 的 `AuthDnsProtocol`；每域/全局延迟，回包在收包时**快照构建**、`loop.call_later` 延迟发出；管理面 `POST /admin/delay` | ✅ 实测（1.0/1.2/2.2s 延迟） |
| 权威端能撤销域名 | `ZoneState.revoke()` 删 A 记录并立 NXDOMAIN 墓碑；`POST /admin/domains/{name}/revoke`；撤名后新查询 rcode=3 | ✅ 实测（直连 UDP 与 HTTP 两路） |
| 缓存未过 TTL 直接答复 | `app/proxy/cache.py` `get_fresh()`；命中返回 `source="cache"`，不发 DNS | ✅ 实测（权威收包计数差值 0） |
| 否则向权威端查询 | `Resolver.query()` 缓存 miss/过期/`refresh=true` 时经 `DnsUdpClient` 发 UDP A 查询 | ✅ |
| 等到本次超时，才可用过期不超过 30 秒的地址 | 陈旧回退只在 `TimeoutError` 分支调用 `cache.get_stale(window=30)`；窗口常量 `STALE_WINDOW_SECONDS=30`（可环境变量覆盖）；边界单测 29.99/30/30.01s | ✅ 实测 stale_age≈0.7s + 边界单测 |
| 并发调用各自计时 | 每次 HTTP 请求独立 `wait_for`、独立 txid/`PendingQuery`；共享一个 UDP socket 读循环 | ✅ 实测 0.356/0.707/1.007s 三个并发调用 |
| 调用超时后，有效回包仍可刷新缓存 | `wait_for(shield(pending.future))`：超时只放弃等待，reader 仍收包并执行 `_ingest()` 写缓存；`pending.timed_out` 标记计入 `late_cache_refreshes` | ✅ 实测（刷新后 age≈0.03s，随后 cache 命中） |
| 收到 NXDOMAIN 清掉该域名缓存地址 | `_ingest()` 遇 rcode=3 即 `cache.evict()` | ✅ 实测 |
| 撤名确认前发出的查询，晚收到旧地址不能再返回或缓存 | 每域 `(epoch, listing_gen)` 围栏：发查询时记录两者；撤名递增纪元并只清该 listing 及更旧的缓存；被撤 listing 的回包入站即 `fenced_drops`，不写缓存；若调用仍在等待则返回 `result="revoked"` | ✅ 两条路径均实测（超时后晚到丢弃 + 等待中收到 revoked） |
| **同一次撤名只生效一次**（webhook 已处理、权威端却没收到回执） | 撤名请求携带 `revocation_id`；权威端在 webhook 与管理应答中回显；代理按 id 幂等，重复投递不再递增纪元/清缓存 | ✅ 实测（11a/11c：`applied=false, cache_evicted=false`） |
| **通知丢失时管理应答仍清原地址** | 无 webhook 时协同接口本地补做围栏+按 listing 代清缓存；撤名前发出的查询因围栏不回写旧地址 | ✅ 实测（12a/12b，`notify=false` 模拟丢回执） |
| **重上架后迟到的确认不清新地址** | 缓存条目带 `listing_gen` 与 `(listing_gen, epoch)` 令牌；撤名只清令牌严格更旧的条目；迟到确认按 `revocation_id` 判重 | ✅ 实测（11b/11c，新地址 10.70.0.51 保留；同代重上架亦有单测） |
| **再次撤名照常生效** | 每次协同撤名生成新的 `revocation_id`，纪元单调递增 | ✅ 实测（11e，epoch 1→2，复查 NXDOMAIN） |
| **同名管理操作可短暂等候，其他域名不受阻** | `app/proxy/locks.py` 按域名的 `asyncio.Lock`，等待上限 1s；撤销/重上架同名串行，其他域名的查询与变更无锁 | ✅ 实测（同名重上架等待 ≈1s，`b.local` 查询 2ms、无锁） |
| 返回地址或失败原因，并标明权威应答/缓存命中/超时回退 | 统一响应 `result` + `source`（`authoritative`/`cache`/`stale_fallback`/`null`）+ `reason`（`nxdomain`/`dns_timeout`/`domain_revoked`/…）+ 中文 `message` | ✅ |
| Docker Compose 可启动的服务 + API 演示 | `Dockerfile`（单镜像两角色）、`docker-compose.yml`（auth-dns + print-proxy，健康检查、UDP 5353 映射 15353）、`app/proxy/static/demo.html` 交互演示页、`scripts/demo.sh`、`scripts/selftest.py` | ✅ 文件齐备；Compose 未在本沙箱实际执行（无 docker 守护进程，见 §8） |
| 交付前核对、自测两种关键情形、写清结果 | `tests/`（21 项）、`scripts/selftest.py`（74 项，连跑两次全过）、本文件 §7 | ✅ |

---

## 2. 架构与关键时序

```
                         Docker Compose / 本地进程
┌───────────────────────────────┐        UDP 5353 (容器内)      ┌──────────────────────────────┐
│  print-proxy (FastAPI/uvicorn) │  A query (txid, epoch=N)      │  auth-dns (dnslib + asyncio)  │
│  :8080                         │ ───────────────────────────▶ │  UDP :5353                    │
│                                │                               │  ZoneState: A/TTL/delay/revoked│
│  GET /v1/a/{d}?timeout=        │  delayed A reply (snapshot)   │  回包收包时构建并快照，        │
│  POST /v1/query                │ ◀───────────────────────────  │  call_later(delay) 后发出     │
│  /demo (HTML)                  │                               │                               │
│  /admin/cache /admin/revoke/*  │  HTTP admin :8081             │  FastAPI admin :8081         │
│  /admin/auth/* (透传)          │ ───────────────────────────▶ │  PUT domains / POST delay /  │
│  /internal/revoked/{d} (webhook)│ ◀─────────────────────────── │  POST revoke → webhook 代理   │
│                                │   revoke 结果(含 webhook 状态)│                               │
│  DnsCache(TTL+30s stale)       │                               └──────────────────────────────┘
│  RevocationRegistry(epoch)     │
│  DnsUdpClient(单 socket 读循环, │
│   txid→PendingQuery)           │
└───────────────────────────────┘
```

**缓存/超时决策（每次调用独立）**

1. 缓存新鲜（`now < fetched_at + ttl`）→ 直接 `cache` 返回，不产生 DNS 报文。
2. 否则生成 txid、记录当前撤名纪元，发出 A 查询，`await wait_for(shield(pending.future), timeout)`。
3. 正常收到当前纪元的 A 回包 → reader 先写缓存，调用返回 `authoritative`。
4. 本次超时 → 标记 `pending.timed_out`；**此时才**查 30 秒陈旧窗口：有 → `stale_fallback`；没有 → `timeout / dns_timeout`。
5. 超时后回包迟到：reader 照常处理——当前纪元有效 A 记录仍刷新缓存（计数 `late_cache_refreshes`）。
6. NXDOMAIN → 清缓存，调用得到 `nxdomain`。

**撤名围栏（epoch fence）时序**（自测场景 9a/9b）

```
t=0.0s  客户端发 Q（timeout=0.8 或 3.0），代理记录 epoch=0，UDP 发往权威端
        权威端收包时旧记录存在 → 构建旧地址回包并快照，调度 t=2.2s（或 1.2s）发送
t≈0.4s  调用 POST /admin/revoke/<d>
          代理 → 权威 POST /admin/domains/<d>/revoke（删记录、立 NXDOMAIN 墓碑）
          权威 → 代理 POST /internal/revoked/<d>（webhook）
          代理 epoch 0→1、清空缓存；撤名确认返回
t≈0.8s  9a：0.8s 调用超时 → 返回 timeout、无地址（等待被 shield，pending 保留）
t≈1.2s  9b：旧回包到达，调用仍在等待 → epoch 不符 → 丢弃 → 返回 revoked、无地址
t≈2.2s  9a：旧回包到达 reader → epoch 不符 → fenced_drops++，不写缓存
之后    新查询 → 权威 NXDOMAIN（延迟清零后立即），缓存始终无旧地址
```

权威端的延迟回包在**收包时刻快照**，因此撤名不会取消已调度的旧回包——这正是“撤名时仍有回包在途”的真实模拟；围栏责任在代理侧的 `(epoch, listing_gen)` 比对。撤名有两条等价入口：代理协同接口（推荐，Demo/自测使用）与直接调权威管理面（权威会 webhook 通知代理建立同样的围栏）。

**同一次撤名只生效一次 + 重上架竞态时序**（自测场景 11/12）

```
t=0    打印机在 10.70.0.41，缓存已写入 （listing_gen=1, epoch=0）
t≈0.1  POST /admin/revoke/<d>（协同）
         代理生成 revocation_id=R，记录 target_listing_gen=1
         代理 → 权威 POST .../revoke?revocation_id=R （权威立 NXDOMAIN 墓碑）
         权威 → 代理 POST /internal/revoked/<d>?revocation_id=R
         代理就 R 应用一次：epoch 0→1，按 listing_gen<=1 清缓存（旧地址消失）
         管理应答返回；代理再就 R 应用一次 → 发现 R 已应用 → 不清第二次
t≈0.2  打印机换地址重新上架：PUT /admin/auth/domains/<d> → listing_gen 1→2
         查询 → 权威给新地址 10.70.0.51 → 缓存条目带 listing_gen=2，TTL=60
t≈0.3  R 的“迟到确认”再次到达（webhook 重放 / 网络重传）
         代理按 R 判重：applied=false，不清缓存
         ⇒ 仍在 TTL 内的新地址保留
t≈0.4  再次撤名：新的 R2，target_listing_gen=2 → epoch 1→2，清掉 listing_gen<=2 的条目
         ⇒ 照常生效，查询 NXDOMAIN
```

若 webhook 确实丢失（场景 12：`notify=false` 模拟），协同接口在收到管理应答后就 R 补齐围栏与按代清除，原地址被清掉；撤名前发出、撤名后迟到的旧回包因 listing 被撤而被围栏丢弃，不会把旧地址写回。同名管理操作在 `app/proxy/locks.py` 的按域锁下短暂排队（上限约 1s），其他域名的查询/变更完全不受影响。

> 为什么“按 id 幂等”而不是“webhook 回执时清一次、管理应答再清一次”：两次清除的时间点不同，第二次会落在重上架之后，把新地址误删。把同一次撤名收敛为一次应用，并让清除按 `listing_gen` 有界，才同时满足“通知丢了也要清”“重上架后迟到确认不清”。

---

## 3. 目录结构

```
.
├── Dockerfile                     # 单镜像，compose 用不同 command 跑两个角色
├── docker-compose.yml             # auth-dns(UDP 5353+admin 8081) + print-proxy(8080)
├── requirements.txt               # 运行时依赖（版本已在 Python 3.11 实测锁定）
├── requirements-dev.txt           # pytest / pytest-asyncio / PyYAML
├── pytest.ini
├── examples/zone.json             # 种子区：正常/短TTL/慢应答/晚刷新/并发/撤名在途 6 个域
├── app/
│   ├── auth_dns/
│   │   ├── state.py               # ZoneState：记录、TTL、延迟、撤名墓碑、计数
│   │   └── server.py              # dnslib UDP 协议（延迟快照发送）+ FastAPI 管理面 + webhook
│   └── proxy/
│       ├── main.py                # FastAPI 路由、生命周期、CORS、异常处理
│       ├── resolver.py            # 缓存策略/独立超时/陈旧回退/围栏/统计
│       ├── dns_client.py          # asyncio UDP 客户端：单读循环 + txid 分发 + shield 友好
│       ├── cache.py               # TTL 缓存 + 30s 陈旧窗口 + 快照
│       ├── epochs.py              # 撤名纪元 + listing_gen + 幂等撤名 id
│       ├── locks.py               # 按域 asyncio 锁（同名管理操作短暂串行）
│       ├── admin_client.py        # 权威管理面 httpx 客户端
│       ├── schemas.py             # 请求模型与校验边界
│       ├── validation.py          # 域名/IP 校验
│       └── static/demo.html       # 交互式 API 演示页（含撤名/重上架竞态场景）
├── scripts/
│   ├── selftest.py                # 端到端自测：拉起真实子进程，74 项断言，输出 JSON 报告
│   └── demo.sh                    # curl 演示（curl|docker|selftest 三种模式）
├── tests/
│   ├── test_core.py               # 缓存边界 + 围栏/幂等撤名/重上架单测（FakeClient）
│   ├── test_race_api.py           # 同名管理操作串行/他域不受阻（ASGI 直调）
│   └── test_api.py                # TestClient：健康检查/演示页/422/缓存结构
└── reports/selftest-report.json   # 最近一次 selftest 机器可读报告（生成产物，gitignore）
```

---

## 4. 快速开始

### 4.1 Docker Compose（推荐）

```bash
docker compose up -d --build
# 等待两个 healthcheck 通过（约 10~20s）
docker compose ps

# 交互式演示页
open http://localhost:8080/demo        # 或 http://localhost:8080/

# 命令行 curl 编排演示（健康检查→正常查址→缓存→超时回退→撤名在途→NXDOMAIN）
./scripts/demo.sh curl                 # 默认 PROXY_URL=http://127.0.0.1:8080
# 或一条命令完成 compose 启动 + 演示：
./scripts/demo.sh docker

# 直接对权威 UDP 端做 dig（宿主机映射 15353 -> 容器 5353/udp）
dig @127.0.0.1 -p 15353 print.campus.local A
dig @127.0.0.1 -p 15353 revoke.inflight.campus.local A   # 撤名后 status: NXDOMAIN

docker compose logs -f print-proxy auth-dns
docker compose down
```

端口：代理 API/演示页 **8080**；权威管理面 **8081**；权威 DNS UDP 容器内 5353，宿主机 **15353/udp**。

### 4.2 本地裸跑（无 Docker，已在本环境实测）

需要 Python 3.11+（开发验证用 3.11.2）：

```bash
python3 -m venv .venv && source .venv/bin/activate   # 若系统无 ensurepip 见下方说明
pip install -r requirements.txt
pip install -r requirements-dev.txt                  # 仅跑测试需要

# 一键端到端自测：自动选空闲端口拉起 auth 与 uvicorn 子进程并跑完 50 项检查
python scripts/selftest.py
# 报告：reports/selftest-report.json；服务日志在脚本打印的临时目录

# 或手动起两个服务（两个终端）：
ZONE_FILE=$PWD/examples/zone.json \
PROXY_INTERNAL_URL=http://127.0.0.1:8080 \
python -m app.auth_dns.server &

AUTH_DNS_HOST=127.0.0.1 AUTH_DNS_PORT=5353 \
AUTH_ADMIN_URL=http://127.0.0.1:8081 \
uvicorn app.proxy.main:app --host 127.0.0.1 --port 8080

./scripts/demo.sh curl
pytest -q
```

环境变量：`AUTH_DNS_HOST/PORT`（代理找权威 UDP）、`AUTH_ADMIN_URL`（代理找权威管理面）、
`STALE_WINDOW_SECONDS`（默认 30）；权威端 `DNS_HOST/DNS_PORT`、`ADMIN_HOST/ADMIN_PORT`、
`ZONE_FILE`、`DEFAULT_DELAY`、`PROXY_INTERNAL_URL`（撤名 webhook 回代理地址）。

> 无 pip/ensurepip 的精简 Debian 环境（本交付沙箱即是）：可 `apt install python3-venv python3-pip`，
> 或 `python3 -m venv /tmp/pp-venv --without-pip` 后用官方 `get-pip.py` 引导，再
> `/tmp/pp-venv/bin/pip install -r requirements.txt -r requirements-dev.txt`。
> 本 README §7 的全部实测均在该 venv（Python 3.11.2）中完成。

---

## 5. API 说明

### 5.1 查询 A 记录

`GET /v1/a/{domain}?timeout=2.0&refresh=false`

`POST /v1/query`

```json
// request
{ "domain": "print.campus.local", "timeout": 2.0, "refresh": false }
```

`timeout`：**本次调用**的最长等候秒数，范围 0.05–30，默认 2.0；并发请求各自独立计时。
`refresh=true`：跳过新鲜缓存强制向权威查询（超时语义与陈旧回退规则不变）。

响应（成功示例，缓存命中）：

```json
{
  "domain": "print.campus.local",
  "result": "ok",                 // ok | nxdomain | timeout | revoked | error
  "source": "cache",             // authoritative | cache | stale_fallback | null
  "answers": ["10.20.0.11", "10.20.0.12"],
  "reason": null,                // dns_timeout | nxdomain | domain_revoked | stale_after_timeout | ...
  "message": "缓存未过 TTL，直接答复",
  "timeout_seconds": 2.0,
  "elapsed_seconds": 0.007,
  "ttl": 30,
  "ttl_remaining_seconds": 29.993,
  "age_seconds": 0.007,
  "stale_age_seconds": null,
  "epoch": 0
}
```

超时回退示例：`result=ok, source=stale_fallback, answers=[...], stale_age_seconds=0.706`，
`message` 注明使用了过期多久（≤30s）的地址。

失败示例（无陈旧可用）：

```json
{ "domain": "timeout.only.campus.local", "result": "timeout", "source": null,
  "answers": [], "reason": "dns_timeout",
  "message": "权威端在 0.40s 内未应答，且没有过期不超过 30s 的缓存地址可回退",
  "elapsed_seconds": 0.403 }
```

撤名围栏（调用仍在等待时旧回包到达）：`result="revoked", reason="domain_revoked", answers=[]`。

参数非法返回 HTTP 422（域名正则、IP、timeout 边界）。交互式文档：`http://localhost:8080/docs`（OpenAPI 已核对，11 个路径全部注册）。

### 5.2 运维与控制接口（代理 :8080）

| 方法/路径 | 作用 |
|---|---|
| `GET /healthz` | 代理健康、陈旧窗口、上游地址 |
| `GET /admin/cache` | 缓存条目（地址/listing_gen/令牌/年龄/剩余 TTL/陈旧年龄）、每域 epoch 与 listing_gen、全部计数、在途 DNS 数 |
| `DELETE /admin/cache/{domain}` | 手动清一条缓存 |
| `POST /admin/revoke/{domain}` | **推荐撤名入口**：协同权威撤名 + 幂等纪元/清缓存；返回 `epoch`、`revocation_id`、`target_listing_gen`、`applied_here`、`cache_evicted`、`webhook_delivered`。`?notify=false`（演示/维护用）模拟权威通知丢失，由管理应答本地补做围栏 |
| `POST /internal/revoked/{domain}` | 权威端撤名 webhook（内部）：按 `revocation_id` 幂等建围栏 + 按 `target_listing_gen` 清缓存 |
| `GET /admin/auth/state` | 透传权威区状态与计数（收包/实发/延迟在途/NXDOMAIN 等） |
| `PUT|POST /admin/auth/domains/{domain}` | 写入/更新 A 记录 `{addresses, ttl, delay?}`（delay 为该域应答延迟秒）；成功后推进 `listing_gen` 并在响应中回显 |
| `POST /admin/auth/domains/{domain}/revoke` | 纯透传权威撤名（权威会尝试 webhook；`?notify=false` 抑制通知，`revocation_id`/`target_listing_gen` 透传） |
| `POST /admin/auth/delay` | `{domain?, seconds}` 设置全局或单域延迟 |
| `POST /admin/auth/reset` | 重置权威区与计数 |

权威管理面也直接暴露在 **:8081**（`/admin/health`、`/admin/state` 等同构），UDP DNS 在 **:5353**（compose 宿主机映射 15353）。

### 5.3 演示域名（`examples/zone.json`）

| 域名 | A 记录 | TTL | 延迟 | 用途 |
|---|---|---|---|---|
| `print.campus.local` | 10.20.0.11/12 | 30 | 0 | 正常查址、缓存命中、NXDOMAIN 清缓存 |
| `ttlshort.campus.local` | 10.20.0.99 | 2 | 0 | TTL 过期重查（自测用 1s TTL 播种） |
| `slow.print.campus.local` | 10.20.0.21 | 10 | 1.8 | 慢应答 |
| `late.refresh.campus.local` | 10.30.0.7 | 1 | 1.2 | 超时回退 + 晚到刷新 |
| `concurrent.campus.local` | 10.40.0.9 | 60 | 1.0 | 并发独立计时 |
| `revoke.inflight.campus.local` | 10.50.0.31 | 60 | 2.2 | 撤名时旧回包在途（超时路径） |

---

## 6. 自测与演示怎么跑

- **`python scripts/selftest.py`**：自包含端到端测试。自动用空闲端口启动 `app.auth_dns.server` 与
  `uvicorn app.proxy.main:app` 两个**真实交付进程**，用真实 UDP/HTTP 跑完 12 组共 74 项断言
  （新增 11 组撤名/重上架交错竞态、12 组通知丢失），控制台彩色 PASS/FAIL，写
  `reports/selftest-report.json`，全部通过退出码 0。
- **`pytest -q`**：21 项快速测试（缓存 30s 边界、围栏两种时序、迟到刷新、NXDOMAIN 驱逐、
  新鲜缓存短路、按 `revocation_id` 幂等撤名、重上架存活、同名管理操作串行/他域不受阻、
  TestClient API 校验/演示页）。
- **`./scripts/demo.sh docker`**：Compose 起栈后执行 curl 编排；**`./scripts/demo.sh curl`**
  对已运行栈演示；浏览器打开 `/demo` 可点按“一键场景”，页面内有实时日志、来源徽标、
  缓存/区状态表和控制表单。

---

## 7. 实测结果（本环境真实执行记录）

环境：Linux 6.8 / Python 3.11.2（venv），依赖 fastapi 0.165.1、uvicorn 0.55.0、dnslib 0.9.26、
httpx 0.29.0、pytest 9.2.0。沙箱内**无 docker/podman 二进制与守护进程**，故 Compose 未实际 `up`；
但 compose YAML 已用 PyYAML 解析校验，且两个容器命令（`python -m app.auth_dns.server`、
`python -m uvicorn app.proxy.main:app`）均以相同解释器/参数在本机真实启动并通过全部场景。

### 7.1 单元/API 测试

```
$ pytest -q
.....................                                                    [100%]
21 passed, 2 warnings in 2.84s
```

（warning 仅为 pytest-asyncio 循环作用域与 Starlette 对 httpx TestClient 的弃用提示，不影响结果。）

### 7.2 端到端自测（连续两次，结果一致）

```
$ python scripts/selftest.py
== SUMMARY: 74 passed, 0 failed (74 checks)
```

第一次运行关键实测数据（节选，完整见 `reports/selftest-report.json` 与运行日志）：

- 正常查址：`source=authoritative`，两条 A 全返回，API `elapsed=0.0008s`，端到端墙钟 0.004s；
  直连 UDP 权威端同样得到两条 A。
- 缓存命中：第二次 `source=cache`，`ttl_remaining=59.993`；权威查询计数 `2 -> 2`（零上游）。
- TTL 过期（ttl=1，sleep 1.3s）：再查 `source=authoritative`，权威计数 `3 -> 4`。
- 超时回退：0.4s 超时调用返回 `source=stale_fallback`，`stale_age_seconds=0.706`，
  API 耗时 0.4013s / 墙钟 0.405s；晚到回包刷新后缓存条目 `age=0.028, ttl_remaining=0.972`，
  随后查询 `source=cache`。
- 纯超时无陈旧：`result=timeout/reason=dns_timeout`，墙钟 0.403s；1.5s 延迟的有效回包晚到后
  缓存出现 `10.60.0.5`（`age=0.03`），再查 cache 命中，`late_cache_refreshes` 计数正确。
- 并发三调用（timeout 0.35/0.7/2.0，权威延迟 1.0s）实测墙钟
  **0.356s / 0.707s / 1.007s**：前两个 timeout 无地址，第三个 authoritative 返回；
  两个短超时耗时差 `e1-e0=0.351s`（与各自超时差 0.35s 吻合），证明各自计时。
- NXDOMAIN 清缓存：协同撤名返回 `epoch=1` 且权威 webhook `delivered=true`；缓存立即无该域；
  代理查询 `result=nxdomain/source=authoritative`；直连 UDP rcode=3。
- **撤名在途 9a（调用已超时）**：Q（timeout=0.8）在 t≈0.4s 撤名时权威 `delayed_in_flight=1`；
  原调用 `elapsed=0.8002` 返回 timeout 且 answers 空；等待 2.3s 旧包到达后缓存无该域、
  `fenced_drops=1`；延迟清零后新查询 NXDOMAIN，旧地址 `10.50.0.31` 全程未返回/未缓存。
- **撤名在途 9b（调用仍在等待）**：延迟 1.2s 的旧回包到达时调用未超时，返回
  `result=revoked/reason=domain_revoked`、answers 空，墙钟 1.205s；`fenced_while_waiting=1`，缓存无条目。
- **撤名/重上架交错 11（本次修复核心）**：
  - 11a 协同撤名：webhook `delivered=true`，管理应答 `applied_here=false, cache_evicted=false`——同一次撤名只生效一次，旧地址由 webhook 恰好清一次。
  - 11b 换地址重上架：`listing_gen 1→2`，查询 `10.70.0.51` 入缓存（`ttl_remaining=59.998`）。
  - 11c 重放原撤名的迟到确认：`applied=false, cache_evicted=false`；缓存仍有 `10.70.0.51`，随后查询 `source=cache`。**新地址未被清掉**。
  - 11d `refresh=true` 仍能正常解析 `10.70.0.51`。
  - 11e 再次撤名：新 `revocation_id`、`epoch 1→2`、缓存被清、查询 NXDOMAIN；全程对照域缓存一直在。
- **通知丢失 12（`notify=false` 模拟权威回执未达）**：
  - 12a 管理应答本地补做围栏：`webhook_delivered=false, applied_here=true, cache_evicted=true, epoch=1`，原地址被清。
  - 12b 撤名前发出的 0.2s 超时查询，其 1.2s 后迟到的旧回包到达 reader → `fenced_drops=3` 累计、不写回缓存；之后查询 NXDOMAIN。
- 校验/UI：空格域名与越界 timeout 均 422；`/healthz` 200；`/demo` 200（含中文标题与新增“撤名/重上架交错竞态”一键场景）；
  演示页内联 JS 通过 `node --check`，13 个 onclick 处理函数全部有定义；`/docs` 200，`/openapi.json` 含全部路径。

### 7.3 `scripts/demo.sh curl` 对默认端口栈（8080/8081/5353）实测

完整跑通两轮。第一轮发现**演示脚本自身**的轮询 grep 模式与 FastAPI 紧凑 JSON（冒号后无空格）
不匹配，导致空轮询约 3s、使 ttl=1 的刷新条目再次过期、第 4 步末查走了权威（产品行为本身由
selftest 证明正确）；已把轮询改为 Python JSON 解析并复验第二轮，关键序列变为：

```
step2 正常查址      source=authoritative
step3 立即再查      source=cache
step4 预置          source=authoritative (elapsed≈1.2s)
step4 0.4s 超时查   source=stale_fallback, stale_age_seconds=0.721
step4 缓存轮询结果  late_cache_refreshes=1（刷新条目 stale_age=0.0）
step4 再查          source=cache  ✅（修复前此处误为 authoritative）
step5 撤名确认      epoch=1, webhook delivered=true（auth-webhook epoch=1）
step5 原 0.8s 调用  result=timeout, source=null, answers=[]
step5 旧包到达后    fenced_drops=1，缓存无 revoke.inflight 条目
step5 新查询        result=nxdomain, source=authoritative
step6 协同撤名      epoch=1, applied_here=false, cache_evicted=false（webhook 恰清一次）
step6 换址重上架    listing_gen=2，查询 10.80.0.2/10.80.0.3 入缓存
step6 迟到确认重放  applied=false, cache_evicted=false；缓存仍有 10.80.0.2/10.80.0.3（TTL≈59.9s）
step6 再次撤名      epoch=2，查询 result=nxdomain
DEMO_EXIT=0
```

交付前核对：`bash -n scripts/demo.sh` 通过；`python -m compileall app scripts tests` 通过；
`docker-compose.yml` YAML 解析通过且含两个服务；`git status` 确认新增文件均在 `app/ scripts/ tests/ examples/`、
`Dockerfile`、`docker-compose.yml`、`requirements*.txt`、`pytest.ini`、`README.md`、`.gitignore`
（`reports/selftest-report.json` 为 gitignore 的生成物）。

---

## 8. 已实现清单与未完成项 / 限制

### 已实现

- 完整可运行的双服务系统（FastAPI 代理 + dnslib UDP 权威 + 各自管理/控制面），单镜像双角色，
  Docker Compose 含健康检查、依赖顺序、UDP 端口映射、种子区挂载与重启策略。
- 全部要求的缓存/超时/陈旧回退/晚到刷新/NXDOMAIN 驱逐/撤名纪元围栏语义，且围栏同时覆盖
  “调用已超时”和“调用仍在等待”两条路径；撤名支持代理协同入口与权威直撤 + webhook 两种触发。
- **同一次撤名只生效一次**：`revocation_id` 幂等（webhook 与管理应答/迟到重放不重复清缓存）；
  **重上架竞态**：缓存条目带 `listing_gen`，撤名清除有界，迟到确认不清重上架新地址；
  **通知丢失**：管理应答本地补做围栏并按代清除，撤名前查询不回写旧地址；
  **再次撤名**照常生效；同名管理操作按域锁短暂排队（≈1s 上限），其他域名不受影响。
- 按调用独立超时与真实并发（asyncio 单 loop、txid 分发、shield 解耦等待与收包）。
- 结构化响应（结果码 + 来源标签 + 原因 + 耗时/TTL/陈旧年龄/纪元）、OpenAPI/Swagger、
  交互式中文演示页（含“撤名/重上架交错竞态”一键场景）、curl 编排脚本、
  74 项端到端自测、21 项 pytest 与 JSON 报告。
- 输入校验（域名形态、IP、timeout/TTL/延迟范围）、CORS、日志、未捕获异常 JSON 化。

### 未完成 / 已知限制（如实说明）

1. **本沙箱没有 Docker/Compose 可执行程序与守护进程**，因此 `docker compose build/up`
   未在本机实际执行；已通过 YAML 校验、依赖安装（同版本 requirements）和逐条运行容器内启动命令
   （`python -m app.auth_dns.server`、`uvicorn app.proxy.main:app`）等价验证。在有 Docker 的环境
   首次 `docker compose up -d --build` 需联网拉 `python:3.12-slim` 与 PyPI 依赖。
2. 仅实现 **A 记录**（任务范围）；AAAA/其他 qtype 返回 NOERROR 空答，未做完整 DNS 区传输、
   DNSSEC、EDNS/大报文与 TCP DNS。
3. 状态为**内存态**：重启后区数据由 `examples/zone.json` 重新种子，运行期通过管理面写入的记录、
   缓存与撤名纪元不持久化（演示用途；生产需接持久化/配置中心）。
4. 管理接口与内部 webhook **无鉴权/TLS**，且 Compose 把 8081 与 15353/udp、8080 映射到宿主机；
   仅限可信演示网络，生产应加认证、网络隔离与 HTTPS。
5. 未做 uvicorn 多 worker 部署（多进程下缓存/纪元不共享）；当前为单 worker asyncio，
   与自测/Compose 配置一致。
6. 延迟调度基于 `loop.call_later` 的软定时，高负载下实际发送会有轻微抖动（实测误差毫秒级）；
   自测断言均留了宽容差。
7. 未编写基于真实浏览器的自动化 UI 测试；演示页通过 JS 语法检查、处理函数绑定核对，
   其后端调用序列由 selftest/demo.sh 等价覆盖。
8. 撤名幂等以 `revocation_id` 去重，每域仅保留最近 32 个 id（`APPLIED_ID_MEMORY`）；远超此窗口的
   极端重复投递（>32 次不同撤名之后重放最老的 id）会退化为一次新撤名。演示与自测时序远小于该窗口。
9. 按域锁等待上限 1s 为软约束：拿不到锁时操作照常进行（本地变更同步、撤名按 id 幂等），
   不保证严格的先后顺序，只保证不会因同名发通知与在途管理调用而死锁。
10. 重上架经代理透传时推进 `listing_gen`；若**绕过代理**直接改权威端（且地址与旧值不同），
    代理在协同撤名时用“撤名前缓存地址 vs 当前缓存地址”兜底保留新地址，但该兜底不覆盖“同名同地址
    重新上架”这一无法区分的极端情形（此时仍按撤名清除，符合“再次撤名照常生效”）。

---

## 9. 复现实验的最短路径

```bash
# 有 Docker：
docker compose up -d --build && ./scripts/demo.sh curl
# 无 Docker（本环境验证方式）：
python -m pip install -r requirements.txt   # 建议先建 venv
python scripts/selftest.py                  # 期望：74 passed, 0 failed
pytest -q                                   # 期望：21 passed
```
