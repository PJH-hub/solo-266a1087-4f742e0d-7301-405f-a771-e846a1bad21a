#!/usr/bin/env bash
#
# API demo for the campus print proxy DNS system.
#
# Usage:
#   ./scripts/demo.sh curl      # walk through the API against an already running stack
#                               # (default; PROXY_URL can override, e.g. http://localhost:8080)
#   ./scripts/demo.sh docker    # docker compose up --build, wait healthy, then curl walkthrough
#   ./scripts/demo.sh selftest  # run scripts/selftest.py (boots its own local processes)
#
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MODE="${1:-curl}"
PROXY_URL="${PROXY_URL:-http://127.0.0.1:8080}"
TMPDIR_RUN="$(mktemp -d -t pp-demo-XXXXXX)"
trap 'rm -rf "$TMPDIR_RUN"' EXIT

c() { curl -sS --max-time 30 "$@"; }
pp() { python3 -m json.tool 2>/dev/null || cat; }
step() { printf '\n\033[1;36m━━ %s ━━\033[0m\n' "$*"; }
ok()   { printf '\033[1;32m%s\033[0m\n' "$*"; }
warn() { printf '\033[1;33m%s\033[0m\n' "$*"; }

wait_proxy() {
  local url="$1" i
  for i in $(seq 1 60); do
    if c --max-time 3 "$url/healthz" >/dev/null 2>&1; then ok "proxy healthy at $url"; return 0; fi
    sleep 1
  done
  echo "proxy did not become healthy at $url" >&2
  return 1
}

walkthrough() {
  local base="$1"
  step "0. 健康检查"
  c "$base/healthz" | pp

  step "1. 初始化演示区（经代理透传到权威端，含延迟配置）"
  c -X PUT "$base/admin/auth/domains/print.campus.local" \
    -H 'Content-Type: application/json' \
    -d '{"addresses":["10.20.0.11","10.20.0.12"],"ttl":30,"delay":0}' | pp
  c -X PUT "$base/admin/auth/domains/late.refresh.campus.local" \
    -H 'Content-Type: application/json' \
    -d '{"addresses":["10.30.0.7"],"ttl":1,"delay":1.2}' | pp
  c -X PUT "$base/admin/auth/domains/revoke.inflight.campus.local" \
    -H 'Content-Type: application/json' \
    -d '{"addresses":["10.50.0.31"],"ttl":60,"delay":2.2}' | pp

  step "2. 正常查址（期望 source=authoritative，两条 A）"
  c "$base/v1/a/print.campus.local?timeout=2" | pp

  step "3. 立即再查（TTL 未过，期望 source=cache，无权威查询）"
  c "$base/v1/a/print.campus.local?timeout=2" | pp

  step "4. 超时回退 + 晚到刷新（late.refresh：TTL=1，权威延迟=1.2s）"
  warn "预置查询（等待权威 1.2s）..."
  c "$base/v1/a/late.refresh.campus.local?timeout=3" | pp
  sleep 1.3
  warn "以 0.4s 超时查询 -> 期望 stale_fallback（过期约 0.7s ≤ 30s）"
  c "$base/v1/a/late.refresh.campus.local?timeout=0.4" | pp
  warn "等待晚到有效回包刷新缓存（轮询计数，JSON 解析）..."
  for _ in $(seq 1 30); do
    c "$base/admin/cache" > "$TMPDIR_RUN/cache.json"
    if python3 -c 'import json,sys
d=json.load(open(sys.argv[1]))
sys.exit(0 if d.get("stats",{}).get("late_cache_refreshes",0) >= 1 else 1)' \
         "$TMPDIR_RUN/cache.json" 2>/dev/null; then break; fi
    sleep 0.1
  done
  c "$base/admin/cache" | pp
  warn "再查一次 -> 期望 source=cache（晚到回包已刷新）"
  c "$base/v1/a/late.refresh.campus.local?timeout=2" | pp

  step "5. 撤名时仍有回包在途（核心围栏场景）"
  c -X DELETE "$base/admin/cache/revoke.inflight.campus.local" >/dev/null
  warn "t=0：发起 timeout=0.8s 查询（权威 2.2s 后才回旧地址 10.50.0.31）"
  c "$base/v1/a/revoke.inflight.campus.local?timeout=0.8" > "$TMPDIR_RUN/q.json" &
  local qpid=$!
  sleep 0.4
  warn "t≈0.4s：撤名确认（协同撤名 -> 权威撤名 + 代理纪元围栏 + 清缓存）"
  c -X POST "$base/admin/revoke/revoke.inflight.campus.local" | pp
  wait "$qpid"
  warn "原 0.8s 调用的返回（期望 result=timeout、answers 为空）："
  pp < "$TMPDIR_RUN/q.json"
  warn "等待 2.3s 让旧地址回包到达 -> 应被围栏丢弃，缓存无该域，fenced_drops 增加"
  sleep 2.3
  c "$base/admin/cache" | pp
  warn "把该域延迟清零后新查询 -> 期望 NXDOMAIN"
  c -X POST "$base/admin/auth/delay" -H 'Content-Type: application/json' \
    -d '{"domain":"revoke.inflight.campus.local","seconds":0}' | pp
  c "$base/v1/a/revoke.inflight.campus.local?timeout=2" | pp

  step "6. 撤名/重上架交错竞态（同一次撤名只生效一次；迟到确认不清新地址）"
  local d="race.demo.campus.local"
  warn "6a 上架并查询（旧地址 10.80.0.1）"
  c -X PUT "$base/admin/auth/domains/$d" -H 'Content-Type: application/json' \
    -d '{"addresses":["10.80.0.1"],"ttl":60,"delay":0}' >/dev/null
  c -X DELETE "$base/admin/cache/$d" >/dev/null
  c "$base/v1/a/$d?timeout=2" > "$TMPDIR_RUN/relist_q1.json"
  pp < "$TMPDIR_RUN/relist_q1.json"
  warn "6b 协同撤名 -> 期望 epoch=1, applied_here=false, cache_evicted=false（webhook 已恰清一次）"
  c -X POST "$base/admin/revoke/$d" > "$TMPDIR_RUN/relist_rev.json"
  pp < "$TMPDIR_RUN/relist_rev.json"
  local rid tgen
  rid="$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["revocation_id"])' "$TMPDIR_RUN/relist_rev.json")"
  tgen="$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["target_listing_gen"])' "$TMPDIR_RUN/relist_rev.json")"
  warn "6c 换地址重新上架（10.80.0.2/10.80.0.3）并查询缓存"
  c -X PUT "$base/admin/auth/domains/$d" -H 'Content-Type: application/json' \
    -d '{"addresses":["10.80.0.2","10.80.0.3"],"ttl":60,"delay":0}' | pp
  c "$base/v1/a/$d?timeout=2" | pp
  warn "6d 重放原撤名的迟到确认 -> 期望 applied=false，新地址仍在缓存"
  c -X POST "$base/internal/revoked/$d?revocation_id=$rid&target_listing_gen=$tgen" | pp
  c "$base/admin/cache" > "$TMPDIR_RUN/relist_cache.json"
  python3 -c 'import json,sys
d=json.load(open(sys.argv[1]))
e=next((x for x in d["entries"] if x["domain"]==sys.argv[2]), None)
print("cache entry after late ack:", e)' "$TMPDIR_RUN/relist_cache.json" "$d"
  warn "6e 再次撤名 -> 期望 epoch 递增，查询 NXDOMAIN"
  c -X POST "$base/admin/revoke/$d" | pp
  c "$base/v1/a/$d?timeout=2" | pp

  step "7. 缓存与计数总览"
  c "$base/admin/cache" | pp
  c "$base/admin/auth/state" | pp

  ok "curl 演示完成。也可打开浏览器访问 $base/demo 使用交互式页面。"
}

case "$MODE" in
  curl)
    wait_proxy "$PROXY_URL"
    walkthrough "$PROXY_URL"
    ;;
  docker)
    if ! command -v docker >/dev/null 2>&1; then
      echo "docker not found in PATH; use './scripts/demo.sh curl' after starting the stack" >&2
      exit 1
    fi
    cd "$ROOT"
    docker compose up -d --build
    wait_proxy "http://127.0.0.1:8080"
    walkthrough "http://127.0.0.1:8080"
    ;;
  selftest)
    PYTHON_BIN="${PYTHON:-python3}"
    cd "$ROOT"
    exec "$PYTHON_BIN" scripts/selftest.py
    ;;
  *)
    echo "unknown mode: $MODE (expected curl|docker|selftest)" >&2
    exit 2
    ;;
esac
