#!/usr/bin/env bash
# 首条命中追踪（watch）—— 可直接运行的 curl walkthrough。
#
# 用法：
#   1) 先启动服务： docker compose up --build
#      （或： PYTHONPATH=. uvicorn app.main:app --port 8080）
#   2) 再运行本脚本： bash examples/tracking_demo.sh
#
# 依赖：curl、python3（仅用于 JSON 美化 / 取字段）。
set -euo pipefail

BASE="${BASE_URL:-http://127.0.0.1:8080}"
PY="${PYTHON:-python3}"
QUERY='数据库慢查询 EXPLAIN 联合索引'

req() {
  local method="$1" path="$2" body="${3:-}" expect="${4:-}"
  echo "\$ curl -sS -X ${method} '${BASE}${path}'${body:+ -d '${body}'}"
  if [[ -n "${body}" ]]; then
    curl -sS -X "${method}" -H 'Content-Type: application/json' -d "${body}" "${BASE}${path}" \
      | "$PY" -m json.tool --no-ensure-ascii 2>/dev/null || true
  else
    curl -sS -X "${method}" "${BASE}${path}" \
      | "$PY" -m json.tool --no-ensure-ascii 2>/dev/null || true
  fi
  echo
}

# 发请求并把响应保存到 /tmp/tracking_resp.json，便于后续取字段。
call_save() {
  local method="$1" path="$2" body="${3:-}"
  if [[ -n "${body}" ]]; then
    curl -sS -X "${method}" -H 'Content-Type: application/json' -d "${body}" "${BASE}${path}" \
      > /tmp/tracking_resp.json
  else
    curl -sS -X "${method}" "${BASE}${path}" > /tmp/tracking_resp.json
  fi
  "$PY" -m json.tool --no-ensure-ascii /tmp/tracking_resp.json
}
jget() { "$PY" -c 'import json,sys; d=json.load(open("/tmp/tracking_resp.json")); print(d'$1')'; }

echo "########## 0. 重置为内置样例（可重复演示） ##########"
req POST /admin/reset '{}'

echo "########## 1. 开始追踪：返回当前首条命中与游标 ##########"
START_BODY="$("$PY" -c 'import json,sys; print(json.dumps({"query": sys.argv[1]}, ensure_ascii=False))' "${QUERY}")"
call_save POST /api/tracking "${START_BODY}"
CURSOR="$(jget "['cursor']")"
TOP_DOC="$(jget "['first_hit']['doc_id']")"
echo "游标: ${CURSOR}"
echo "当前首条: ${TOP_DOC}"

echo "########## 2. 索引上线：改稿（修订号变化） ##########"
DOC_JSON="$(curl -sS "${BASE}/api/docs/${TOP_DOC}")"
EDIT_BODY="$("$PY" - <<'PY' "${DOC_JSON}"
import json, sys
doc = json.loads(sys.argv[1])
print(json.dumps({"body": doc["body"] + "\n【curl追踪标记】TRK-CURL-REV-01"}, ensure_ascii=False))
PY
)"
req PUT "/api/docs/${TOP_DOC}" "${EDIT_BODY}"

echo "########## 3. 撤稿 -> 首条换走；恢复 -> 换走又换回 ##########"
req POST "/api/docs/${TOP_DOC}/retract" '{}'
req POST "/api/search" "$("$PY" -c 'import json,sys; print(json.dumps({"query": sys.argv[1], "top_k": 1}, ensure_ascii=False))' "${QUERY}")"
req POST "/api/docs/${TOP_DOC}/restore" '{}'

echo "########## 4. 带原搜索词与游标补查：按上线顺序列出变化 + 新游标 ##########"
CHECK_BODY="$("$PY" -c 'import json,sys; print(json.dumps({"query": sys.argv[1], "cursor": sys.argv[2]}, ensure_ascii=False))' "${QUERY}" "${CURSOR}")"
call_save POST /api/tracking/check "${CHECK_BODY}"
OLD_CURSOR="${CURSOR}"
CURSOR="$(jget "['cursor']")"
echo "旧游标: ${OLD_CURSOR}"
echo "新游标: ${CURSOR}"

echo "########## 5. 旧游标重复使用 -> 409；搜索词不一致 -> 422 ##########"
req POST /api/tracking/check "$("$PY" -c 'import json,sys; print(json.dumps({"query": sys.argv[1], "cursor": sys.argv[2]}, ensure_ascii=False))' "${QUERY}" "${OLD_CURSOR}")"
req POST /api/tracking/check "$("$PY" -c 'import json,sys; print(json.dumps({"query": "不相关搜索词", "cursor": sys.argv[1]}, ensure_ascii=False))' "${CURSOR}")"

echo "########## 6. 连续 9 次发布后补查 -> 410 游标过期，重新开始追踪 ##########"
for i in $(seq 0 8); do
  BODY="$("$PY" -c 'import json,sys; print(json.dumps({"body": "值班积压发布 TRK-CURL-BACKLOG-" + sys.argv[1]}, ensure_ascii=False))' "$i")"
  curl -sS -X PUT -H 'Content-Type: application/json' -d "${BODY}" \
    "${BASE}/api/docs/runbook-alert-oncall" > /dev/null
done
echo "已产生 9 次发布（落后 9 > 上限 8）"
req POST /api/tracking/check "$("$PY" -c 'import json,sys; print(json.dumps({"query": sys.argv[1], "cursor": sys.argv[2]}, ensure_ascii=False))' "${QUERY}" "${CURSOR}")"
req POST /api/tracking "${START_BODY}"

echo "########## 完成 ##########"
echo "交互式文档: ${BASE}/docs"
