#!/usr/bin/env bash
# Rebuild the fictional refund-chat example into ./run from this folder.
set -euo pipefail
cd "$(dirname "$0")"
vm() { python3 ../../skills/proofbook/scripts/manual.py "$@"; }
rm -rf run
vm init --run run --contract contract.json --issue-key DEMO-128
vm add --run run --criterion a1 --kind screenshot --artifact shots/a1-4.png \
  --steps-file a1-steps.json --attach refund-request.json \
  --expected "접수번호가 적힌 완료 카드, 환불 요청 1건" \
  --actual "완료 카드에 접수번호 R-20261211-0042, 환불 요청 1건 생성" --collector capture
vm add --run run --criterion a2 --kind screenshot --artifact shots/a2-2.png \
  --steps-file a2-steps.json \
  --expected "상담사 연결 안내, 환불 요청 없음" \
  --actual "30일 경과 안내와 상담사 연결 버튼, 환불 요청 0건" --collector capture
vm add --run run --criterion a3 --kind command --artifact tests.txt \
  --step "환불 흐름의 자동 테스트를 실행합니다." \
  --step "요청 접수, 환불 가능 기간 판정, 채팅 흐름 테스트 28개를 확인합니다." \
  --expected "모두 통과" --actual "28개 모두 통과" --collector ci
for c in a1 a2 a3; do vm judge --run run --criterion "$c" --judge-output "j-$c.txt"; done
vm build --run run
vm check --run run
