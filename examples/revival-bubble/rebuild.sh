#!/usr/bin/env bash
# Rebuild the fictional revival-bubble example into ./run from this folder.
set -euo pipefail
cd "$(dirname "$0")"
vm() { python3 ../../skills/proofbook/scripts/manual.py "$@"; }
rm -rf run
vm init --run run --contract contract.json --issue-key DEMO-214
vm add --run run --criterion a1 --kind http --artifact bestsellers.json \
  --step "AI 상담을 끈 데모 쇼핑몰에서 베스트셀러 상품을 불러옵니다." \
  --step "상담 설정 화면에서 '이 말풍선 띄우고 다시 켜기'를 눌러 말풍선을 만들고, 저장된 문구와 상품을 확인합니다." \
  --expected "판매 중 상품이 최대 3개 오고, 만든 말풍선에 같은 상품과 '요즘 베스트셀러예요' 문구가 담깁니다." \
  --actual "판매 중 상품 3개가 왔고, 만든 말풍선에도 같은 상품 3개가 같은 순서로 '요즘 베스트셀러예요' 문구와 함께 담겼습니다." \
  --collector api
vm add --run run --criterion a2 --kind command --artifact ranking.txt \
  --step "베스트셀러 상품을 20번 불러오고 응답 시간을 잽니다." \
  --step "같은 쇼핑몰의 최근 30일 판매 순위를 따로 조회해 응답과 비교합니다." \
  --step "판매 순서 규칙을 자동 테스트로 확인합니다." \
  --expected "최근 30일 판매 수량에서 환불 수량을 뺀 순서로 상품이 오고, 응답은 95%가 1.5초 안에 끝납니다." \
  --actual "응답은 95%가 0.57초 안에 끝났습니다. 다만 데모 쇼핑몰의 최근 30일 판매가 1건뿐이라 여러 상품의 판매 순서는 자동 테스트로만 확인했습니다." \
  --collector ci
vm add --run run --criterion a3 --kind screenshot --artifact shots/a3-2.png --steps-file a3-steps.json \
  --expected "상담창과 상품 카드가 쇼핑몰 화면보다 먼저 보이고, 상황별로 정해진 모양으로 보입니다." \
  --actual "상담창과 상품 카드가 먼저 보였고, 네 가지 상황 모두 정해진 모양으로 보였습니다." \
  --collector capture
vm add --run run --criterion a4 --kind screenshot --artifact shots/a4-6.png --steps-file a4-steps.json \
  --expected "닫으면 AI 상담은 꺼진 채 남고, '이어 하기'는 남은 단계부터 열립니다. 마치면 AI 상담이 켜지고, 말풍선을 켜면 쇼핑몰에 말풍선이 뜹니다." \
  --actual "닫은 뒤 AI 상담은 꺼진 채 남았고, '이어 하기'는 보던 단계부터 열렸습니다. '시작하기'와 '켜기'를 누르자 쇼핑몰에 말풍선이 떴습니다." \
  --collector capture
for c in a1 a2 a3 a4; do vm judge --run run --criterion "$c" --judge-output "j-$c.txt"; done
vm build --run run
vm check --run run || true
