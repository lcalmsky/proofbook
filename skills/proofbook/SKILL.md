---
name: proofbook
description: Turn a finished, verified change into a customer-manual style guide page (cover, what changed, scenarios step by step with screenshots and numbered marks, verdicts, evidence in fold-outs) plus a one-page 16:9 deploy announcement slide. Use when the user says 검증 가이드 문서 만들어줘, 검증 매뉴얼 만들어줘, 배포한 기능 가이드 문서로 정리해줘, 배포 공지 장표 만들어줘.
---

# proofbook

Builds one HTML page that a non-developer can read like a product manual:

1. Cover: title, scenario list, overall verdict
2. 이번 업무: what was wrong before, what is different now, what was left unchanged
3. 검증 순서: one row per scenario with its verdict
4. One chapter per scenario: each step as a screenshot (left) with numbered boxes and the
   matching explanation (right); expected vs actual result; raw evidence (logs, JSON,
   command output) only inside a `증거 원문 보기` fold-out
5. 배포 요약 장표: a 16:9 slide for a company-wide "we shipped this" post. It carries no
   verdicts, only the screens, `이전에는` / `이제는`, the date, and the ticket key

The engine is `scripts/manual.py` (Python 3, standard library only). Read
`scripts/REFERENCE.md` (contract fields, commands, `check`) before the first run. Below,
`VM="python3 <this skill dir>/scripts/manual.py"`.

## Rules

- Write every reader-facing sentence (titles, story, step text, captions) for someone who
  has never seen the code: one action or one observed result per step, no file paths,
  class names, log keys, or JSON. Technical material goes in as evidence files only.
- The verdict is not yours to give if you produced the evidence. Use a separate subagent
  as the judge (step 4).
- Do not publish anywhere unless the user asks. A page that shows customer data stays local.

## Steps

### 1. Collect the story

From the conversation, the PR, or the ticket, gather and confirm with the user only what is
missing:

- `title`: the work, in plain Korean (e.g. `도움말 채팅에서 바로 환불 요청하기`)
- `story.before` / `story.after`: what users saw go wrong, and what differs now
- `environment`: where it was verified (e.g. `dev 환경, 테스트 사이트`)
- `guardrails`: what was deliberately left unchanged, each with a `source`
- `acceptance`: one item per scenario: `id` (`a1`, `a2`, ...), `title`, `when`, `then`,
  `evidence` (`screenshot`, `http`, `command`, or `query`), and `screen` (`false` only for
  a scenario with no screen, such as an automated test run)

### 2. Create the run

Pick a run directory (for example `./proofbook/<short-name>`), write `contract.json`
(see `scripts/REFERENCE.md`), then:

```bash
$VM init --run <run dir> --contract contract.json [--issue-key <TICKET>]
```

`--issue-key` only prints the ticket on the page; nothing is sent to Jira by these steps.

### 3. Record each scenario

For a `screen: true` scenario, go through it in the browser and take one screenshot per
user-visible step (any browser tool that can screenshot and report element positions).
For each step, mark what the reader should look at:

```text
box = [ (el.x - area.x) / area.w * 100,
        (el.y - area.y) / area.h * 100,
        el.w / area.w * 100,
        el.h / area.h * 100 ]
```

`el` is the target element's bounding box and `area` is the captured region, both in the
same CSS pixel space. When no positions are available, estimate the box by eye and check it
on the built page. Write a steps file:

```json
[
  {"text": "상담창 위쪽의 상담사 연결 버튼을 누릅니다.",
   "screenshot": "shots/s1-02.png",
   "caption": "상담사 연결 버튼",
   "local_only": false,
   "marks": [{"box": [62.5, 3.1, 14.0, 4.2], "text": "상담사 연결 버튼"}]}
]
```

Screenshot paths are read from the current directory, not from the steps file's folder;
absolute paths are safest. A step you could not capture keeps its `text` and drops
`screenshot`; it renders as a placeholder.

Set `local_only: true` on a capture that shows customer data. One such step makes the
whole scenario local-only: its screenshots, `--artifact`, `--attach` contents, and slide
card all stay out of `manual-shared.html`. The `--expected` / `--actual` text and the step
text always appear, so never put customer names, numbers, or emails there. Then:

```bash
$VM add --run <run dir> --criterion a1 --kind screenshot --artifact <main evidence> \
  --steps-file a1-steps.json [--attach <log or json>]... \
  --expected "<what should happen>" --actual "<what happened>" --collector <who collected>
```

For a `screen: false` scenario, pass `--step "<text>"` lines instead of `--steps-file`, and
put the command output in `--artifact`.

### 4. Judge

Start a subagent that did not collect the evidence. Give it `<run dir>/contract.json` and
the files under `<run dir>/evidence/`, and ask for exactly one line per scenario:

```text
VM_VERDICT criterion=a1 verdict=pass
```

followed by a short reason. Save each answer to a file and record it:

```bash
$VM judge --run <run dir> --criterion a1 --judge-output a1-judge.txt
```

### 5. Build and check

```bash
$VM build --run <run dir>
$VM check --run <run dir>
```

`check` must exit 0 (every scenario judged, every screen scenario has a capture, nothing
tampered). If it prints `BLOCK:` lines, fix those and run both again.

Look at `<run dir>/manual.html` yourself at desktop and phone width: confirm each numbered
box sits on its target, and fix the `marks` and re-run `add`, `judge`, `build` if not.
Click one capture: it opens enlarged with the same boxes, and a second click closes it.

### 6. Hand over

Give the user `manual.html` (full, local) and `manual-shared.html` (local-only scenarios
hidden). To share, only when asked: first search `manual-shared.html` for customer names, phone
numbers, and emails; if any appear, do not share it and fix the source text. Then upload
`manual-shared.html` wherever the team shares pages.