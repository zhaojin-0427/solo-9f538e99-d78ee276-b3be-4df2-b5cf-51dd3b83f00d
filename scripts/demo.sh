#!/usr/bin/env bash
# 社区玩具换物站 —— 命令行演示脚本（配合 docker compose 或本地 uvicorn 使用）。
# 用法：
#   bash scripts/demo.sh                 # 演示 http://localhost:8000
#   BASE_URL=http://127.0.0.1:8000 bash scripts/demo.sh
# 前提：服务已用 SEED_ON_START=1 启动（compose 默认即是），库中为 12 户演示数据。
# 脚本依次演示：主线 3 户闭环办成（含重复确认幂等）、拒绝落空并释放暂留、
# 凑不成告知、共享模式下玩具被别组换走导致第二组落空。
set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BASE_URL="${BASE_URL:-http://localhost:8000}"
PY="${PYTHON:-python3}"
VIEW=("$PY" "$SCRIPT_DIR/demo_view.py")

section() { printf '\n\033[1;36m──────── %s ────────\033[0m\n' "$*"; }
say() { printf '\033[1m%s\033[0m\n' "$*"; }

# 从 JSON 响应中取字段（用 python3，避免依赖 jq）。
jget() { "$PY" -c 'import sys,json; print(json.load(sys.stdin).get(sys.argv[1], ""))' "$1"; }

post_json() { # path body-json
  curl -sS -H 'Content-Type: application/json' -X POST "$BASE_URL$1" --data "$2"
}
pretty() { "$PY" -m json.tool --no-ensure-ascii 2>/dev/null || cat; }

section "0. 健康检查与登记总览"
curl -sS "$BASE_URL/api/health" | pretty
echo
curl -sS "$BASE_URL/api/households" | "${VIEW[@]}" registry

section "1. 主线：H01 小车家发起，找最少人数闭环（锁定暂留）"
say "POST /api/inquiries  {initiator_household_no: H01, reserve_locks: true}"
RESP=$(post_json /api/inquiries '{"initiator_household_no":"H01","reserve_locks":true}')
echo "$RESP" | pretty
INQ=$(echo "$RESP" | jget inquiry_no)
say "征询号：$INQ；交换顺序（第 1 步先让发起人收到愿收玩具）："
echo "$RESP" | "${VIEW[@]}" steps

section "2. 三户逐户确认（H01 重复确认一次，验证幂等）"
for HH in H01 H01 H02 H03; do
  say "POST /api/inquiries/$INQ/confirm  household=$HH decision=confirm"
  post_json "/api/inquiries/$INQ/confirm" "{\"household_no\":\"$HH\",\"decision\":\"confirm\"}" \
    | "${VIEW[@]}" confirm
done

section "3. 凭征询号查结果（应 completed + 交接单 JD-0001）"
curl -sS "$BASE_URL/api/inquiries/$INQ" | "${VIEW[@]}" result

section "4. 落空演示 A：H04/H05 二人环，H05 拒绝 -> 征询失败、释放 T04/T05"
RESP2=$(post_json /api/inquiries '{"initiator_household_no":"H04","reserve_locks":true}')
INQ2=$(echo "$RESP2" | jget inquiry_no)
say "新建征询 $INQ2；H04 先确认，H05 拒绝"
post_json "/api/inquiries/$INQ2/confirm" '{"household_no":"H04","decision":"confirm"}' >/dev/null
post_json "/api/inquiries/$INQ2/confirm" '{"household_no":"H05","decision":"reject","note":"这周不想换了"}' | pretty
echo
say "查询 $INQ2："
curl -sS "$BASE_URL/api/inquiries/$INQ2" | "${VIEW[@]}" reason
say "T04/T05 状态（应恢复 available）："
curl -sS "$BASE_URL/api/households" | "${VIEW[@]}" toys T04 T05

section "5. 凑不成演示：H06 玩偶的愿收链进入 T07/T08 环但不经过 H06"
post_json /api/inquiries '{"initiator_household_no":"H06","reserve_locks":true}' | "${VIEW[@]}" nocycle

section "6. 落空演示 B：共享模式两个同环征询，A 先办妥，B 最后确认时发现玩具已被换走"
A=$(post_json /api/inquiries '{"initiator_household_no":"H09","reserve_locks":false}' | jget inquiry_no)
B=$(post_json /api/inquiries '{"initiator_household_no":"H09","reserve_locks":false}' | jget inquiry_no)
say "同环两个共享征询：A=$A，B=$B"
for HH in H09 H10 H11 H12; do
  post_json "/api/inquiries/$A/confirm" "{\"household_no\":\"$HH\",\"decision\":\"confirm\"}" >/dev/null
done
say "A 组全部确认已办妥（JD 单生成）"
for HH in H09 H10 H11; do
  post_json "/api/inquiries/$B/confirm" "{\"household_no\":\"$HH\",\"decision\":\"confirm\"}" >/dev/null
done
say "B 组最后一户 H12 确认 -> 交接复核拦截："
post_json "/api/inquiries/$B/confirm" '{"household_no":"H12","decision":"confirm"}' | "${VIEW[@]}" confirm

section "完成。交互式演示请打开 $BASE_URL/docs"
