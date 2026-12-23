#!/bin/bash
# One interview against a running cadence, from an empty account to a scorecard.
#
#   docker compose up --build --wait && tools/smoke.sh
set -euo pipefail

API="${1:-http://localhost:8000}"
WEB="${2:-http://localhost:3000}"
TOKEN=""

call() {
  curl -fsS -H 'Content-Type: application/json' -H "Authorization: Bearer $TOKEN" "$@"
}

ask() {
  call -N -X POST "$API/sessions/$1/stream" | grep '^event: done' > /dev/null
  echo "asked"
}

answer() {
  call "$API/sessions/$1/answers" -d "{\"content\": \"$2\"}" > /dev/null
  echo "answered"
}

TOKEN="$(call "$API/auth/register" -d "{
  \"email\": \"smoke-$(date +%s)@example.com\",
  \"password\": \"correct-horse-battery\",
  \"display_name\": \"Smoke\"
}" | jq -er .access_token)"

id="$(call "$API/sessions" -d '{
  "role_title": "Backend Engineer",
  "focus_areas": ["PostgreSQL"],
  "job_description": "Requirements\n- Three years with PostgreSQL in production"
}' | jq -er .id)"

ask "$id"
answer "$id" "I ran the ticket release for a festival."
ask "$id"
answer "$id" "It served 1.9 million people, with a p95 of 40 ms."
call -X POST "$API/sessions/$id/complete" | jq -er '"scored \(.overall)"'
call "$API/sessions/$id/tool-calls" | jq -er '"\(length) tool calls, \(map(select(.ok)) | length) of them fine"'

curl -fsS "$WEB" | grep -i '<title>' > /dev/null
echo "the page is up"
