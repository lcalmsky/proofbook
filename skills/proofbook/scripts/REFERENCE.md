# manual.py reference

`manual.py` turns a verified change into one HTML guide page. It needs Python 3 and
nothing else. Use contract format 2 (the default).

## Contract

```json
{
  "title": "Help chat: hand-off to a human agent",
  "story": {
    "before": "What users saw go wrong before this work.",
    "after": "What is different now."
  },
  "environment": "staging, demo workspace",
  "goal": "One sentence: the change a person will see.",
  "guardrails": [{"rule": "Billing flow is unchanged.", "source": "request"}],
  "acceptance": [
    {"id": "a1", "title": "Hand off from the header button",
     "when": "Press the header button in the chat", "then": "The hand-off is recorded once",
     "evidence": "screenshot", "screen": true},
    {"id": "a2", "title": "Automated tests",
     "when": "Run the related tests", "then": "All pass",
     "evidence": "command", "screen": false}
  ]
}
```

- `title`, `story.before`, `story.after`, `goal`, and every item's `id`, `title`,
  `when`, `then` are non-empty. `id` values are unique.
- `evidence` is one of `screenshot`, `http`, `command`, `query`.
- `screen` defaults to `true`; `false` marks a scenario with no screen.
- `guardrails` is an array of `{rule, source}` and may be empty.
- `environment` is optional. Each acceptance item may carry `reproduce_minutes`, a
  non-negative integer.

## Commands

```text
manual.py init  --run DIR --contract FILE [--issue-key KEY]...
manual.py add   --run DIR --criterion ID --kind KIND --artifact PATH
                (--step TEXT... | --steps-file FILE) [--attach PATH]...
                --expected TEXT --actual TEXT --collector NAME [--local-only]
manual.py judge --run DIR --criterion ID --judge-output FILE
manual.py build --run DIR
manual.py check --run DIR
```

`init` validates the contract, copies it to `DIR/contract.json`, and writes
`DIR/meta.json`. `--issue-key` only prints the ticket key on the page.

`add` copies the primary artifact into `DIR/evidence/` and stores its sha256. It deletes
that criterion's earlier verdict, so judge again after every `add`. Text artifacts and all
texts are masked: auth headers, cookies, token/secret/password keys, common API token
shapes, and JWTs become `***`. Personal data (names, phone numbers, emails) is not masked.

`--steps-file` takes a JSON array of
`{"text", "screenshot", "caption", "local_only", "marks"}`. A screenshot must be PNG, JPEG,
or WebP; its path is read from the current directory. `marks` is an optional array of
`{"box": [x, y, w, h], "text": "..."}`, where `box` is the target rectangle in percent
(0 to 100) of the screenshot and `text` is the numbered note. `--attach` (repeatable) adds
extra evidence such as logs or JSON; it renders only inside the evidence fold-out.

`--local-only`, or one steps entry with `local_only: true`, makes the scenario local-only:
its screenshots, artifact, attachment contents, and slide card stay out of
`manual-shared.html`. Step text and `--expected` / `--actual` are always shown.

`judge` stores a verdict only from a line `VM_VERDICT criterion=<ID> verdict=<pass|fail>`
in the judge output file.

`build` writes `DIR/manual.html` (everything) and `DIR/manual-shared.html` (local-only
scenarios hidden).

## check

`check` exits 0 only when every scenario has evidence and a `pass` verdict, every
`screen: true` scenario has at least one step screenshot, and no evidence file changed
after its verdict. Otherwise it prints one `BLOCK:` line per reason and exits 1. Exit 2
means the command itself could not run.

## Not supported

`--help` also lists `card`, `exception`, and `publish`, and `init` accepts `--gate-key`,
`--owner`, and `--slack`. They belong to the workflow this tool came from. In proofbook,
`exception` and `publish` fail because their helper programs are not shipped, so no file
in the working directory can turn a failing `check` into a pass. The only override is an
approval program you name yourself in the `VERIFY_MANUAL_APPROVAL` environment variable.
