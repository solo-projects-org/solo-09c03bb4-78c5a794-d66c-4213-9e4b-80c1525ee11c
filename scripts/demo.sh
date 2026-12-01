#!/usr/bin/env bash
# 钢板涂层复检核算 API —— 可直接试跑的 curl 请求序列。
#
# 用法：
#   bash scripts/demo.sh                 # 目标 http://127.0.0.1:8000
#   API_BASE_URL=http://localhost:8000 bash scripts/demo.sh
#   PLATE=P-MY-001 bash scripts/demo.sh  # 指定固定板号（重复运行需换号或先清库）
#
# 依赖：curl、bash；json 美化可选（有 python3 时自动使用）。
set -euo pipefail

BASE="${API_BASE_URL:-http://127.0.0.1:8000}"
PLATE="${PLATE:-P-$(date +%Y%m%d%H%M%S)-$$}"

pp() {
  if command -v python3 >/dev/null 2>&1; then
    python3 -m json.tool 2>/dev/null || cat
  else
    cat
  fi
}

# 发起请求并打印“请求行 + 响应”。$1=METHOD $2=PATH $3=JSON-BODY(可选)
run() {
  local method="$1" path="$2" body="${3:-}"
  echo
  echo "------------------------------------------------------------------------------"
  echo "\$ curl -sS -X ${method} '${BASE}${path}'"$([ -n "$body" ] && echo " \\" || true)
  if [ -n "$body" ]; then
    echo "    -H 'Content-Type: application/json' \\"
    echo "    -d '${body}'"
    curl -sS -X "$method" -H 'Content-Type: application/json' -d "$body" "$BASE$path" | pp
  else
    curl -sS -X "$method" "$BASE$path" | pp
  fi
  echo
}

echo "== 等待服务健康：${BASE}/health =="
for i in $(seq 1 60); do
  if curl -sS --max-time 3 "$BASE/health" 2>/dev/null | grep -q '"status"[[:space:]]*:[[:space:]]*"ok"'; then
    echo "服务已就绪。本次板号：${PLATE}"
    break
  fi
  sleep 0.5
  [ "$i" -eq 60 ] && { echo "服务 30s 内未就绪，请先 docker compose up --build 或启动 uvicorn"; exit 1; }
done

# 1) 登记钢板 1200 x 600 mm
run POST /plates "{\"plate_no\":\"${PLATE}\",\"length_mm\":1200,\"width_mm\":600}"

# 2) 序号 1：整板合格
run POST "/plates/${PLATE}/inspections" \
  '{"seq":1,"x1":0,"y1":0,"x2":1200,"y2":600,"verdict":"pass","note":"整板初检合格"}'

# 3) 序号 2：局部返涂 300x200 = 60000 mm²（矩形 [100,100]-[400,300]）
run POST "/plates/${PLATE}/inspections" \
  '{"seq":2,"x1":100,"y1":100,"x2":400,"y2":300,"verdict":"repaint","note":"划伤返涂区"}'

# 4) 迟到补录序号 3：左上角 200x200 合格；与序号2重叠 100x100 按序号3改判
run POST "/plates/${PLATE}/inspections" \
  '{"seq":3,"x1":0,"y1":0,"x2":200,"y2":200,"verdict":"pass","note":"迟到的高序号复检单"}'

# 5) 读取已核算面积（期望 pass=670000 repaint=50000 uninspected=0）
run GET "/plates/${PLATE}/areas"

# 6) 撤单序号 3 -> 恢复序号2的判定（期望 pass=660000 repaint=60000）
run POST "/plates/${PLATE}/inspections/3/cancel"

# 7) DELETE 撤单序号 2 -> 恢复序号1整板合格（期望 pass=720000）
run DELETE "/plates/${PLATE}/inspections/2"

# 8) 查看全部检验单（含已撤单）
run GET "/plates/${PLATE}/inspections?include_cancelled=true"

# 9) 手动重算（幂等）
run POST "/plates/${PLATE}/recalculate"

# 10) 错误路径示例：重复序号 -> 409；越界矩形 -> 422
run POST "/plates/${PLATE}/inspections" \
  '{"seq":1,"x1":0,"y1":0,"x2":1200,"y2":600,"verdict":"pass"}'
run POST "/plates/${PLATE}/inspections" \
  '{"seq":99,"x1":0,"y1":0,"x2":1201,"y2":10,"verdict":"pass"}'

echo
echo "=============================================================================="
echo "试跑完成。板号 ${PLATE}。可在 ${BASE}/docs 交互查看，或："
echo "  curl -sS ${BASE}/plates/${PLATE}/areas | python3 -m json.tool"
