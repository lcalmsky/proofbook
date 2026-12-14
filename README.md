# proofbook

AI 코딩 에이전트가 검증한 변경을 **제품 사용 매뉴얼처럼 읽히는 HTML 한 장**으로 만드는 Claude Code 플러그인입니다.

Turn a change your coding agent verified into a product-manual style HTML guide: step
screenshots with numbered marks, an independent verdict per scenario, raw evidence folded
away, and a one-page deploy announcement slide.

![표지](docs/images/1-cover.png)

## 왜 만들었나

에이전트에게 일을 맡길 때는 세 가지를 분명히 하라고들 합니다. 무엇을 원하는지(목표), 무엇을
건드리면 안 되는지(가드레일), 끝났는지 어떻게 확인할지(검증 방법)입니다. 앞의 둘은 정하기
쉽지만, 검증을 테스트와 CI 로만 하면 사람이 같은 과정을 다시 재현해 보게 됩니다. 어디가 어떻게
바뀌었고 어떤 순서로 확인하면 되는지 다시 물어보게 되기도 합니다.

proofbook 은 검증 결과를 사람이 따라 읽을 수 있는 매뉴얼로 남기고, 매뉴얼이 완성되지 않으면
완료로 넘기지 않습니다.

## 만들어지는 것

- **표지와 이번 업무**: 이전에는 무엇이 문제였고 이제는 무엇이 다른지, 일부러 바꾸지 않은 것
- **검증 순서**: 시나리오 목록과 판정
- **시나리오별 장**: 단계마다 화면 캡처, 캡처 위 번호 상자, 번호별 설명, 기대한 결과와 실제 결과
- **증거 원문 보기**: 로그, JSON, 명령 출력은 펼쳐보기 안에만
- **배포 요약 장표**: 회사 전체에 "이런 기능을 배포했다"고 알리는 16:9 한 장. 판정 표시 없음

![시나리오](docs/images/2-scenario.png)

![배포 요약 장표](docs/images/3-slide.png)

예시는 두 개입니다. GitHub 에서는 소스로 보이니 내려받아 브라우저로 여세요.

- [examples/refund-chat/manual.html](examples/refund-chat/manual.html): 시나리오 3개의 작은 예시
- [examples/revival-bubble/manual.html](examples/revival-bubble/manual.html): 화면 12장, 실패 판정 1개, 화면 없는 시나리오 2개가 들어간 큰 예시

캡처를 누르면 크게 보입니다. 각 폴더의 `rebuild.sh` 를 실행하면 같은 예시를 `run/` 에 다시 만듭니다.

## 지키는 규칙

- 판정은 증거를 모으지 않은 별도 에이전트가 `VM_VERDICT criterion=<id> verdict=<pass|fail>` 줄로 내립니다
- 판정이 없거나, 화면 시나리오에 캡처가 없거나, 판정 뒤에 증거가 바뀌면 `check` 가 막습니다
- 고객 정보가 보이는 단계에 `local_only` 를 표시하면 그 시나리오의 화면, 증거, 첨부, 장표 카드가 공유본에서 빠집니다
- 글로 된 증거의 토큰, 쿠키, 비밀번호 같은 값은 자동으로 `***` 로 가립니다. 이름, 전화번호, 이메일과 화면 캡처 안의 내용은 가리지 않으니 공유 전에 확인하세요

## 설치

Claude Code 에서:

```text
/plugin marketplace add lcalmsky/proofbook
/plugin install proofbook@proofbook
```

Python 3 만 있으면 됩니다. 외부 패키지는 쓰지 않습니다.

## 사용

변경을 검증할 때 Claude Code 에 이렇게 말합니다.

```text
검증 가이드 문서 만들어줘
```

에이전트가 계약(제목, 이전/이후, 시나리오)을 정리하고, 단계마다 화면을 캡처해 번호 상자를 계산하고,
별도 에이전트에게 판정을 받은 뒤 `manual.html` 과 `manual-shared.html` 을 만듭니다. 절차는
[skills/proofbook/SKILL.md](skills/proofbook/SKILL.md), 명령과 계약 형식은
[skills/proofbook/scripts/REFERENCE.md](skills/proofbook/scripts/REFERENCE.md) 에 있습니다.

## License

MIT
