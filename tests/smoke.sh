#!/usr/bin/env bash
# 网页自测脚本：对运行中的服务发起真实 HTTP 请求，核对页面结论。
# 用法：tests/smoke.sh [BASE_URL]   默认 http://127.0.0.1:8000
set -u
BASE="${1:-http://127.0.0.1:8000}"
JAR="$(mktemp)"
PASS=0; FAIL=0

req() { curl -sS -L -b "$JAR" -c "$JAR" "$@"; }

check() { # check <描述> <html> <应包含的字符串>
  if printf '%s' "$2" | grep -qF "$3"; then
    printf 'PASS  %s\n' "$1"; PASS=$((PASS+1))
  else
    printf 'FAIL  %s  （未找到：%s）\n' "$1" "$3"; FAIL=$((FAIL+1))
  fi
}

echo "== 1. 设置配方 白70/蓝20/黄10，允差 0.5 =="
H=$(req "$BASE/recipe" \
  --data-urlencode 'color=白' --data-urlencode 'percent=70' \
  --data-urlencode 'color=蓝' --data-urlencode 'percent=20' \
  --data-urlencode 'color=黄' --data-urlencode 'percent=10' \
  --data-urlencode 'tol=0.5')
check "配方保存成功" "$H" "配方已保存"

echo "== 2. 配方合计非 100 应被拒 =="
H=$(req "$BASE/recipe" \
  --data-urlencode 'color=白' --data-urlencode 'percent=70' \
  --data-urlencode 'color=蓝' --data-urlencode 'percent=25' \
  --data-urlencode 'tol=0.5')
check "合计非100被拒" "$H" "必须等于 100%"

echo "== 3. 添加三只桶 A(1000) B(500) C(2000) =="
H=$(req "$BASE/buckets" --data-urlencode 'name=A桶' --data-urlencode 'capacity=1000')
check "A桶已添加" "$H" "已添加桶「A桶」"
req "$BASE/buckets" --data-urlencode 'name=B桶' --data-urlencode 'capacity=500' >/dev/null
req "$BASE/buckets" --data-urlencode 'name=C桶' --data-urlencode 'capacity=2000' >/dev/null

echo "== 4. A桶加色浆 白700/蓝200/黄100 =="
req "$BASE/ops/add" --data-urlencode 'bucket_id=1' --data-urlencode 'color=白' --data-urlencode 'grams=700' >/dev/null
req "$BASE/ops/add" --data-urlencode 'bucket_id=1' --data-urlencode 'color=蓝' --data-urlencode 'grams=200' >/dev/null
H=$(req "$BASE/ops/add" --data-urlencode 'bucket_id=1' --data-urlencode 'color=黄' --data-urlencode 'grams=100')
check "加色浆已登记" "$H" "已登记"
check "A桶判定合格" "$H" 'class="ok">合格<'

echo "== 5. 非整克登记应被拒 =="
H=$(req "$BASE/ops/add" --data-urlencode 'bucket_id=1' --data-urlencode 'color=白' --data-urlencode 'grams=10.5')
check "非整克被拒" "$H" "按整克登记"

echo "== 6. 转倒 A→B 100 克、A→C 850 克 =="
req "$BASE/ops/transfer" --data-urlencode 'src_id=1' --data-urlencode 'dst_id=2' --data-urlencode 'grams=100' >/dev/null
H=$(req "$BASE/ops/transfer" --data-urlencode 'src_id=1' --data-urlencode 'dst_id=3' --data-urlencode 'grams=850')
N=$(printf '%s' "$H" | grep -o 'class="ok">合格<' | wc -l)
[ "$N" = "3" ] && { echo "PASS  三桶全部合格"; PASS=$((PASS+1)); } || { echo "FAIL  三桶全部合格（实际合格数 $N）"; FAIL=$((FAIL+1)); }

echo "== 7. 墨量不足/超容量的新登记应被拒 =="
H=$(req "$BASE/ops/transfer" --data-urlencode 'src_id=1' --data-urlencode 'dst_id=2' --data-urlencode 'grams=2000')
check "转倒墨量不足被拒" "$H" "墨量不足"
H=$(req "$BASE/ops/add" --data-urlencode 'bucket_id=1' --data-urlencode 'color=白' --data-urlencode 'grams=5000')
check "加色浆超容量被拒" "$H" "超过桶容量"

echo "== 8. 坏更正：第1步 白700→100，第5步将墨量不足，应被拒并指出第一笔冲突 =="
H=$(req "$BASE/ops/1/correct" --data-urlencode 'grams=100')
check "更正被拒" "$H" "更正未保存"
check "指出第一笔冲突（第5步）" "$H" "第5步"
check "冲突原因：墨量不足" "$H" "墨量不足"
check "提示原记录照旧" "$H" "原记录和配方判断照旧"
H=$(req "$BASE/")
check "原记录仍是 700 克" "$H" "加入「白」色浆 700 克"

echo "== 9. 超容量更正：第1步 白700→1200，应被拒 =="
H=$(req "$BASE/ops/1/correct" --data-urlencode 'grams=1200')
check "更正被拒" "$H" "更正未保存"
check "冲突在第1步" "$H" "第1步"
check "冲突原因：超容量" "$H" "超过桶容量"

echo "== 10. 好更正：第2步 蓝200→150，三桶应由合格变不合格并标须撤下 =="
H=$(req "$BASE/ops/2/correct" --data-urlencode 'grams=150')
check "更正成功" "$H" "核对通过"
check "提示须撤下" "$H" "须撤下"
check "撤下名单含A桶" "$H" "「A桶」"
check "撤下名单含B桶" "$H" "「B桶」"
check "撤下名单含C桶" "$H" "「C桶」"
H=$(req "$BASE/")
N=$(printf '%s' "$H" | grep -o 'class="pull"' | wc -l)
[ "$N" = "3" ] && { echo "PASS  三桶均标须撤下"; PASS=$((PASS+1)); } || { echo "FAIL  三桶均标须撤下（实际 $N）"; FAIL=$((FAIL+1)); }
check "新配比 白73.68%" "$H" "73.68%"
check "新配比 蓝15.79%" "$H" "15.79%"
check "结论为不合格" "$H" 'class="ng">不合格<'

echo "== 11. 更正回 200 克：恢复合格，撤下标记自动取消 =="
H=$(req "$BASE/ops/2/correct" --data-urlencode 'grams=200')
check "更正成功" "$H" "没有桶由合格变为不合格"
H=$(req "$BASE/")
N=$(printf '%s' "$H" | grep -o 'class="ok">合格<' | wc -l)
[ "$N" = "3" ] && { echo "PASS  三桶恢复合格"; PASS=$((PASS+1)); } || { echo "FAIL  三桶恢复合格（实际 $N）"; FAIL=$((FAIL+1)); }
N=$(printf '%s' "$H" | grep -o 'class="pull"' | wc -l)
[ "$N" = "0" ] && { echo "PASS  撤下标记已取消"; PASS=$((PASS+1)); } || { echo "FAIL  撤下标记已取消（实际 $N）"; FAIL=$((FAIL+1)); }

echo "== 12. 再次更正 蓝200→150：产生新的撤下提示，/api/pulls 只查撤下状态 =="
req "$BASE/ops/2/correct" --data-urlencode 'grams=150' >/dev/null
P=$(curl -sS "$BASE/api/pulls")
N=$(printf '%s' "$P" | grep -oE '"status"[[:space:]]*:[[:space:]]*"open"' | wc -l)
[ "$N" = "3" ] && { echo "PASS  轮询返回 3 条开放提示"; PASS=$((PASS+1)); } || { echo "FAIL  轮询开放提示数=$N（应为 3）"; FAIL=$((FAIL+1)); }
check "轮询清单含 A/B/C 桶" "$P" '"bucket_name":"A桶"'
REV=$(printf '%s' "$P" | grep -oE '"rev"[[:space:]]*:[[:space:]]*[0-9]+' | head -1 | grep -oE '[0-9]+')
IDS=$(printf '%s' "$P" | grep -oE '"id"[[:space:]]*:[[:space:]]*[0-9]+' | grep -oE '[0-9]+')
AID=$(printf '%s' "$IDS" | head -1)
[ -n "$REV" ] && [ -n "$AID" ] && { echo "PASS  解析到 rev=$REV 与首条提示 id=$AID"; PASS=$((PASS+1)); } || { echo "FAIL  无法解析 rev/alert id"; FAIL=$((FAIL+1)); }

echo "== 13. rev 未变时只回 unchanged，不重发清单 =="
U=$(curl -sS "$BASE/api/pulls?rev=$REV")
if printf '%s' "$U" | grep -qE '"unchanged"[[:space:]]*:[[:space:]]*true' && ! printf '%s' "$U" | grep -q '"alerts"'; then
  echo "PASS  清单没变：unchanged 且不含 alerts"; PASS=$((PASS+1))
else
  echo "FAIL  未按增量契约返回：$U"; FAIL=$((FAIL+1))
fi
OLDREV=$((REV - 1))
FULL=$(curl -sS "$BASE/api/pulls?rev=$OLDREV")
printf '%s' "$FULL" | grep -q '"alerts"' && { echo "PASS  旧 rev 轮询返回全量清单（断线恢复）"; PASS=$((PASS+1)); } || { echo "FAIL  旧 rev 未返回全量"; FAIL=$((FAIL+1)); }

echo "== 14. 点「已撤下」按提示实例确认 A（JSON，无重载） =="
R=$(curl -sS -X POST -H 'Accept: application/json' "$BASE/pull-alerts/$AID/confirm")
check "确认成功 ok=true" "$R" '"ok":true'
check "首次确认非 duplicate" "$R" '"duplicate":false'
N=$(printf '%s' "$R" | grep -oE '"status"[[:space:]]*:[[:space:]]*"open"' | wc -l)
[ "$N" = "2" ] && { echo "PASS  确认后响应清单剩 2 条"; PASS=$((PASS+1)); } || { echo "FAIL  确认后清单数=$N（应为 2）"; FAIL=$((FAIL+1)); }
H=$(req "$BASE/")
N=$(printf '%s' "$H" | grep -o 'class="pull"' | wc -l)
[ "$N" = "2" ] && { echo "PASS  页面行内「须撤下」标记剩 2 处"; PASS=$((PASS+1)); } || { echo "FAIL  行内标记数=$N（应为 2）"; FAIL=$((FAIL+1)); }

echo "== 15. 两端交错：同一旧提示重复确认 → 幂等 duplicate =="
R=$(curl -sS -X POST -H 'Accept: application/json' "$BASE/pull-alerts/$AID/confirm")
check "重复确认幂等" "$R" '"duplicate":true'

echo "== 16. 同桶清掉旧提示后再次被标记，迟到的旧确认应退回(409)并带新提示 =="
req "$BASE/ops/2/correct" --data-urlencode 'grams=200' >/dev/null   # 恢复合格，自动关闭 B/C
req "$BASE/ops/2/correct" --data-urlencode 'grams=150' >/dev/null   # 再次标记，产生新 episode
P2=$(curl -sS "$BASE/api/pulls")
NEW_AID=$(printf '%s' "$P2" | grep -oE '"id"[[:space:]]*:[[:space:]]*[0-9]+' | grep -oE '[0-9]+' | head -1)
[ "$NEW_AID" != "$AID" ] && { echo "PASS  A桶新提示 id=$NEW_AID 不同于旧提示 $AID"; PASS=$((PASS+1)); } || { echo "FAIL  新提示 id 未变化"; FAIL=$((FAIL+1)); }
CODE=$(curl -sS -o /tmp/smoke-stale.json -w '%{http_code}' -X POST -H 'Accept: application/json' "$BASE/pull-alerts/$AID/confirm")
[ "$CODE" = "409" ] && { echo "PASS  迟到旧确认被退回 HTTP 409"; PASS=$((PASS+1)); } || { echo "FAIL  旧确认状态码=$CODE（应为 409）"; FAIL=$((FAIL+1)); }
check "退回响应标记 stale" "$(cat /tmp/smoke-stale.json)" '"stale":true'
check "退回响应带回新提示 id" "$(cat /tmp/smoke-stale.json)" "\"id\":$NEW_AID"
P3=$(curl -sS "$BASE/api/pulls")
check "新提示仍在当前清单" "$P3" "\"id\":$NEW_AID"
if printf '%s' "$P3" | grep -qF "\"id\":$AID"; then
  echo "FAIL  旧提示 $AID 仍出现在开放清单中"; FAIL=$((FAIL+1))
else
  echo "PASS  旧提示 $AID 未被重新打开"; PASS=$((PASS+1))
fi

echo "== 17. 确认新提示；无 JS 表单路径返回 302；旧 clear_pull 路由兼容 =="
R=$(curl -sS -X POST -H 'Accept: application/json' "$BASE/pull-alerts/$NEW_AID/confirm")
check "新提示确认成功" "$R" '"ok":true'
BID=$(printf '%s' "$(curl -sS "$BASE/api/pulls")" | grep -oE '"id"[[:space:]]*:[[:space:]]*[0-9]+' | grep -oE '[0-9]+' | head -1)
CODE=$(curl -sS -o /dev/null -w '%{http_code}' -X POST "$BASE/pull-alerts/$BID/confirm")
[ "$CODE" = "302" ] && { echo "PASS  表单方式确认返回 302 重定向"; PASS=$((PASS+1)); } || { echo "FAIL  表单确认状态码=$CODE（应为 302）"; FAIL=$((FAIL+1)); }
CODE=$(curl -sS -o /dev/null -w '%{http_code}' -X POST "$BASE/buckets/3/clear_pull")
[ "$CODE" = "302" ] && { echo "PASS  旧 /buckets/3/clear_pull 路由仍可用(302)"; PASS=$((PASS+1)); } || { echo "FAIL  clear_pull 状态码=$CODE"; FAIL=$((FAIL+1)); }
P5=$(curl -sS "$BASE/api/pulls")
check "全部确认后清单为空" "$P5" '"alerts":[]'

rm -f "$JAR" /tmp/smoke-stale.json
echo
echo "结果：$PASS 通过，$FAIL 失败"
[ "$FAIL" = "0" ]
