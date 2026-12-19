#!/usr/bin/env bash
# Script to submit a new product order

BODY='{"jsonrpc":"2.0","id":"1","method":"tools/call","params":{"name":"submit_order","arguments":{"order_id":"ord-new-3003","run_id":"run-local-001","kind":"new_product","client_name":"Halden Trail","request_text":"We have tried two refund bots. Both were fast, and both refunded things our policy says not to, so my team now checks every one by hand. I dont care who or what writes the code. I care that every refund follows the policy, that my team stops spending its day on the routine ones, and that when the policy changes, which it does every season, the software changes the same week without a project. If this works, we have three more desks like it.","world":{"mcp_url":"http://127.0.0.1:9000/mcp","factory_token":"local-factory-token","app_token":"local-app-token"},"virtual_now":"2026-12-17T12:33:00Z"}}}'

TS=$(date +%s)
SIG=$(printf '%s.%s' "$TS" "$BODY" | openssl dgst -sha256 -hmac "$SECRET" -hex | sed 's/^.* //')

curl -i -X POST http://127.0.0.1:8080/mcp \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $SECRET" \
  -H "X-SimHours-Signature: t=$TS,v1=$SIG" \
  --data-binary "$BODY"


