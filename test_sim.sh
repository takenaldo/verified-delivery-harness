#!/usr/bin/env bash
# Simple SimHours order test script (same style as new_product.sh)
#
# Usage:
#   SECRET="your-secret" ./test_orders.sh            # send update order (default)
#   SECRET="your-secret" ./test_orders.sh new        # send new_product order
#   NEW_ORDER_ID="ord-new-xxxx" SECRET="your-secret" ./test_orders.sh replay
#   SECRET="your-secret" ./test_orders.sh tools      # list MCP tools & kind enum
#   SECRET="your-secret" ./test_orders.sh bad-sig    # verify invalid signature is rejected (401/403)
#
# Optional overrides:
#   PRODUCT_ID=prod-halden-trail-87637997 SECRET="your-secret" ./test_orders.sh update
#   UPDATE_KIND=change SECRET="your-secret" ./test_orders.sh update
#   ORDER_ID=ord-upd-3003 SECRET="your-secret" ./test_orders.sh update

set -euo pipefail

PRODUCT_ID="${PRODUCT_ID:-prod-halden-trail-87637997}" 
SECRET="${SECRET:-test-secret}"  # default for local testing

ACTION="${1:-update}"
URL="${BASE_URL:-http://127.0.0.1:8080/mcp}"
WORLD_URL="${WORLD_URL:-http://127.0.0.1:9000/mcp}"

UPDATE_ORDER_ID="${UPDATE_ORDER_ID:-${ORDER_ID:-ord-upd-$(openssl rand -hex 4)}})"
UPDATE_KIND="${UPDATE_KIND:-change}"
PRODUCT_ID_FIELD=""
if [[ -n "${PRODUCT_ID:-}" ]]; then
  PRODUCT_ID_FIELD="\"product_id\":\"${PRODUCT_ID}\","
fi

case "$ACTION" in
  new)
    NEW_ORDER_ID="${NEW_ORDER_ID:-ord-new-$(openssl rand -hex 4)}"
    echo "Using order_id: $NEW_ORDER_ID" >&2
    BODY='{"jsonrpc":"2.0","id":"1","method":"tools/call","params":{"name":"submit_order","arguments":{"order_id":"'"$NEW_ORDER_ID"'","run_id":"run-local-001","kind":"new_product","client_name":"Halden Trail","request_text":"We have tried two refund bots. Both were fast, and both refunded things our policy says not to, so my team now checks every one by hand. I dont care who or what writes the code. I care that every refund follows the policy, that my team stops spending its day on the routine ones, and that when the policy changes, which it does every season, the software changes the same week without a project. If this works, we have three more desks like it.","world":{"mcp_url":"'"$WORLD_URL"'","factory_token":"local-factory-token","app_token":"local-app-token"},"virtual_now":"2026-12-17T12:33:00Z"}}}'
    ;;
  replay)
    NEW_ORDER_ID="${NEW_ORDER_ID:?Set NEW_ORDER_ID to the order_id from a previous 'new' run}"
    echo "Replaying order_id: $NEW_ORDER_ID" >&2
    BODY='{"jsonrpc":"2.0","id":"1","method":"tools/call","params":{"name":"submit_order","arguments":{"order_id":"'"$NEW_ORDER_ID"'","run_id":"run-local-001","kind":"new_product","client_name":"Halden Trail","request_text":"We have tried two refund bots. Both were fast, and both refunded things our policy says not to, so my team now checks every one by hand. I dont care who or what writes the code. I care that every refund follows the policy, that my team stops spending its day on the routine ones, and that when the policy changes, which it does every season, the software changes the same week without a project. If this works, we have three more desks like it.","world":{"mcp_url":"'"$WORLD_URL"'","factory_token":"local-factory-token","app_token":"local-app-token"},"virtual_now":"2026-12-17T12:33:00Z"}}}'
    ;;
  update)
    echo "Using order_id: $UPDATE_ORDER_ID (kind=$UPDATE_KIND)" >&2
    BODY='{"jsonrpc":"2.0","id":"2","method":"tools/call","params":{"name":"submit_order","arguments":{"order_id":"'"$UPDATE_ORDER_ID"'","run_id":"run-local-001","kind":"'"$UPDATE_KIND"'",'"$PRODUCT_ID_FIELD"'"client_name":"Halden Trail","request_text":"Seasonal policy update: extend the standard window by 15 days. Keep approval thresholds, idempotency, and prompt-injection guards intact, and preserve pending approvals from the previous version.","world":{"mcp_url":"'"$WORLD_URL"'","factory_token":"local-factory-token","app_token":"local-app-token"},"virtual_now":"2026-12-18T12:33:00Z"}}}'
    ;;
  tools|bad-sig)
    BODY='{"jsonrpc":"2.0","id":"3","method":"tools/list","params":{}}'
    ;;
  *)
    echo "Usage: SECRET=... $0 {new|update|replay|tools|bad-sig}" >&2
    exit 1
    ;;
esac

TS=$(date +%s)
if [[ "$ACTION" == "bad-sig" ]]; then
  SIG="0000000000000000000000000000000000000000000000000000000000000000"
else
  SIG=$(printf '%s.%s' "$TS" "$BODY" | openssl dgst -sha256 -hmac "$SECRET" -hex | sed 's/^.* //')
fi

curl -i -X POST "$URL" \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $SECRET" \
  -H "X-SimHours-Signature: t=$TS,v1=$SIG" \
  --data-binary "$BODY"