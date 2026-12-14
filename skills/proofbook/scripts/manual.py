#!/usr/bin/env python3
"""verify-manual: the three criteria contract, evidence, judge verdict, and manual page.

A delivery run writes a contract before its approval gate, collects evidence with a
lane call that is not the implementing call, has a judge answer with a VM_VERDICT
line, and builds a page a person can replay. `check` is the fail-closed gate every
caller runs. Standard library only.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
DEFAULT_STATE_ROOT = Path.home() / ".proofbook" / "state"
DEFAULT_APPROVAL = Path("/proofbook-disabled/approval.py")
DEFAULT_JIRA = Path("/proofbook-disabled/jira.py")
DEFAULT_SLACK = Path("/proofbook-disabled/slack.py")
DEFAULT_IM = Path("/proofbook-disabled/share")

EVIDENCE_KINDS = ("screenshot", "http", "command", "query")
EVIDENCE_LABELS = {
    "screenshot": "화면 캡처",
    "http": "요청과 응답",
    "command": "명령 출력",
    "query": "쿼리 결과",
}
TEXT_KINDS = {"http", "command", "query"}
MASK = "***"
VERDICT_RE = re.compile(r"^\s*VM_VERDICT\s+criterion=(\S+)\s+verdict=(pass|fail)\s*$", re.M)
ISSUE_KEY_RE = re.compile(r"^[A-Z][A-Z0-9]+-\d+$")
URL_RE = re.compile(r"https?://[^\s<>()\[\]\"']+")


class ManualError(RuntimeError):
    pass


def utcnow() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def verify_state_root() -> Path:
    return Path(os.environ.get("VERIFY_MANUAL_STATE") or DEFAULT_STATE_ROOT).expanduser()


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ManualError(f"cannot read {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ManualError(f"invalid JSON in {path}: {exc}") from exc


def normalize_key(value: str) -> str:
    key = value.strip().upper()
    if not ISSUE_KEY_RE.match(key):
        raise ManualError(f"invalid issue key: {value!r}")
    return key


def parse_slack(value: str | None) -> dict | None:
    if not value:
        return None
    parsed: dict[str, str] = {}
    for part in value.split(","):
        if "=" not in part:
            raise ManualError(f"invalid --slack value: {value!r}; expected via=caller,thread_ts=TS")
        name, _, item = part.partition("=")
        parsed[name.strip()] = item.strip()
    if parsed.get("via") != "caller":
        raise ManualError(f"invalid --slack via: {parsed.get('via')!r}; expected caller")
    if not parsed.get("thread_ts"):
        raise ManualError("--slack requires thread_ts")
    return {"via": "caller", "thread_ts": parsed["thread_ts"]}


# ---------------- contract ----------------


def validate_contract(contract: Any, fmt: int = 1) -> list[str]:
    if not isinstance(contract, dict):
        return ["contract must be a JSON object"]
    problems: list[str] = []
    goal = contract.get("goal")
    if not isinstance(goal, str) or not goal.strip():
        problems.append("goal is empty")
    guardrails = contract.get("guardrails", [])
    if guardrails is None:
        guardrails = []
    if not isinstance(guardrails, list):
        problems.append("guardrails must be an array")
    else:
        for index, guardrail in enumerate(guardrails):
            if not isinstance(guardrail, dict):
                problems.append(f"guardrails[{index}] must be an object")
                continue
            if not isinstance(guardrail.get("rule"), str) or not guardrail["rule"].strip():
                problems.append(f"guardrails[{index}].rule is empty")
    acceptance = contract.get("acceptance")
    if not isinstance(acceptance, list) or not acceptance:
        problems.append("acceptance must contain at least one item")
        return problems
    seen: set[str] = set()
    for index, item in enumerate(acceptance):
        if not isinstance(item, dict):
            problems.append(f"acceptance[{index}] must be an object")
            continue
        cid = item.get("id")
        if not isinstance(cid, str) or not cid.strip():
            problems.append(f"acceptance[{index}] has no id")
        elif cid in seen:
            problems.append(f"duplicate acceptance id: {cid}")
        else:
            seen.add(cid)
        for field in ("when", "then"):
            value = item.get(field)
            if not isinstance(value, str) or not value.strip():
                problems.append(f"acceptance[{index}].{field} is empty")
        if item.get("evidence") not in EVIDENCE_KINDS:
            problems.append(
                f"acceptance[{index}].evidence must be one of {', '.join(EVIDENCE_KINDS)}"
            )
        minutes = item.get("reproduce_minutes")
        if minutes is not None and (
            not isinstance(minutes, int) or isinstance(minutes, bool) or minutes < 0
        ):
            problems.append(f"acceptance[{index}].reproduce_minutes must be a non-negative integer")
        if fmt == 2:
            if not isinstance(item.get("title"), str) or not item["title"].strip():
                problems.append(f"acceptance[{index}].title is empty")
            screen = item.get("screen", True)
            if not isinstance(screen, bool):
                problems.append(f"acceptance[{index}].screen must be a boolean")
    if fmt == 2:
        title = contract.get("title")
        if not isinstance(title, str) or not title.strip():
            problems.append("title is empty")
        story = contract.get("story")
        if not isinstance(story, dict):
            problems.append("story must be an object")
        else:
            for field in ("before", "after"):
                value = story.get(field)
                if not isinstance(value, str) or not value.strip():
                    problems.append(f"story.{field} is empty")
    return problems


def run_format(run: Path) -> int:
    path = run / "meta.json"
    if not path.is_file():
        return 1
    try:
        meta = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 1
    if isinstance(meta, dict) and meta.get("format") == 2:
        return 2
    return 1


def load_contract(run: Path) -> dict:
    contract = read_json(run / "contract.json")
    problems = validate_contract(contract, run_format(run))
    if problems:
        raise ManualError("invalid contract: " + "; ".join(problems))
    return contract


def load_meta(run: Path) -> dict:
    meta = read_json(run / "meta.json")
    if not isinstance(meta, dict) or meta.get("required") is not True:
        raise ManualError(f"invalid meta.json in {run}: required must be true")
    return meta


# ---------------- masking ----------------


_HEADER_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])"
    r"([\"']?\s*(?:proxy-authorization|authorization|set-cookie|cookie|x-api-key|x-auth-token)"
    r"[\"']?\s*:\s*)([^\n]*)"
)


_ARRAY_HEADER_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])"
    r"([\"']?\s*(?:proxy-authorization|authorization|set-cookie|cookie|x-api-key|x-auth-token)"
    r"[\"']?\s*:\s*)\["
)


def _find_array_close(text: str, start: int) -> int:
    depth = 0
    quote = ""
    i = start
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = ""
        elif ch in ('"', "'"):
            quote = ch
        elif ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _mask_header_arrays(text: str) -> str:
    out = []
    pos = 0
    for match in _ARRAY_HEADER_RE.finditer(text):
        if match.start() < pos:
            continue
        open_pos = match.end() - 1
        close = _find_array_close(text, open_pos)
        out.append(text[pos:match.start()])
        out.append(match.group(1) + MASK)
        if close < 0:
            return "".join(out)
        pos = close + 1
    out.append(text[pos:])
    return "".join(out)


def _mask_headers(text: str) -> str:
    return _HEADER_RE.sub(_mask_header, text)


def _find_quote_close(value: str, opener: str, start: int) -> int:
    if opener == '\\"':
        i = start
        while True:
            i = value.find('"', i)
            if i < 0:
                return -1
            if i >= 1 and value[i - 1] == "\\":
                return i - 1
            i += 1
    if opener == '"':
        i = start
        while True:
            i = value.find('"', i)
            if i < 0:
                return -1
            if i >= 1 and value[i - 1] == "\\":
                i += 1
                continue
            return i
    return value.find(opener, start)


def _mask_header(match: re.Match) -> str:
    prefix, value = match.group(1), match.group(2)
    if value.startswith(MASK):
        return prefix + MASK + _mask_headers(value[len(MASK):])
    stripped = prefix.lstrip()
    before = match.string[match.start() - 1] if match.start() else ""
    if value.lstrip().startswith("["):
        close = value.find("]")
        if close < 0:
            return prefix + MASK
        return prefix + MASK + _mask_headers(value[close + 1:])
    start = 0
    if stripped[:1] in ('"', "'"):
        if stripped[0] == '"' and before == "\\":
            opener = '\\"'
        else:
            opener = stripped[0]
        if opener != '\\"' and value[:1] == opener:
            start = 1
    elif value[:1] in ('"', "'"):
        opener = value[0]
        start = 1
    elif value.startswith('\\"'):
        opener = '\\"'
        start = 2
    else:
        return prefix + MASK
    cut = _find_quote_close(value, opener, start)
    if cut < 0:
        return prefix + MASK
    return prefix + MASK + _mask_headers(value[cut:])
_BEARER_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+")
_BASIC_RE = re.compile(r"(?i)\bbasic\s+[A-Za-z0-9._~+/=-]+")
_HAR_NAME_RE = re.compile(
    r'(?is)"name"\s*:\s*"(?:proxy-authorization|authorization|set-cookie|cookie'
    r'|x-api-key|x-auth-token)"'
)
_HAR_VALUE_RE = re.compile(r'(?is)("value"\s*:\s*")((?:\\.|[^"\\])*)(")')


def _mask_har_header_values(text: str) -> str:
    def replace(match: re.Match) -> str:
        full = match.string
        start = full.rfind("{", 0, match.start())
        close = full.find("}", match.end())
        if start < 0 or close < 0:
            return match.group(0)
        if not _HAR_NAME_RE.search(full[start:close]):
            return match.group(0)
        return match.group(1) + MASK + match.group(3)

    return _HAR_VALUE_RE.sub(replace, text)
_SECRET_KV_RE = re.compile(
    r"(?i)([\"']?[A-Za-z0-9_]*(?:token|secret|password|passwd|api[_-]?key|access[_-]?key"
    r"|private[_-]?key)[A-Za-z0-9_]*[\"']?)(\s*[=:]\s*[\"']?)([^\"'\s,;&}]+)"
)
_EMPTY_MARKER_RE = re.compile(r"(?i)^\(?(?:none|null|n/a|-)\)?$")
_PLAIN_COUNT_RE = re.compile(r"^\d[\d,]*(?:\s+[A-Za-z]+)*$")
_GITHUB_RE = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})")
_ATATT_RE = re.compile(r"\bATATT[A-Za-z0-9_=-]{8,}")
_XOX_RE = re.compile(r"\bxox[abprs]-[A-Za-z0-9-]+")
_SK_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{8,}")
_AWS_RE = re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\b")


_COUNT_TOKEN_KEY_RE = re.compile(
    r"(?i)^(?:(?:tokens|token_count|token_usage)"
    r"|[A-Za-z0-9_.]*(?:[_-]tokens| tokens|_token_count|_token_usage))$"
)


def _is_plain_token_fact(key: str, value: str) -> bool:
    bare = key.strip(" \"'")
    if "token" not in bare.lower():
        return False
    if not _COUNT_TOKEN_KEY_RE.match(bare):
        return False
    if _EMPTY_MARKER_RE.match(value):
        return True
    return bool(_PLAIN_COUNT_RE.match(value))


def _mask_secret_value(match: re.Match) -> str:
    key, sep, value = match.group(1), match.group(2), match.group(3)
    if _is_plain_token_fact(key, value):
        return match.group(0)
    trailing = value[len(value.rstrip("\\")):]
    return f"{key}{sep}{MASK}{trailing}"


def mask_text(text: str) -> str:
    text = _mask_har_header_values(text)
    text = _mask_header_arrays(text)
    text = _mask_headers(text)
    text = _BEARER_RE.sub("Bearer " + MASK, text)
    text = _BASIC_RE.sub("Basic " + MASK, text)
    text = _SECRET_KV_RE.sub(_mask_secret_value, text)
    text = _GITHUB_RE.sub(MASK, text)
    text = _ATATT_RE.sub(MASK, text)
    text = _XOX_RE.sub(MASK, text)
    text = _SK_RE.sub(MASK, text)
    text = _AWS_RE.sub(MASK, text)
    text = _JWT_RE.sub(MASK, text)
    return text


# ---------------- artifact helpers ----------------


def image_mime(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def safe_suffix(path: Path) -> str:
    suffix = path.suffix.lower()
    return suffix if re.fullmatch(r"\.[a-z0-9]{1,8}", suffix) else ""


def find_criterion(contract: dict, criterion: str) -> dict:
    for item in contract.get("acceptance") or []:
        if isinstance(item, dict) and item.get("id") == criterion:
            return item
    raise ManualError(f"unknown criterion: {criterion}")


def criterion_record(run: Path, criterion: str) -> Path:
    return run / "evidence" / f"{criterion}.json"


def judge_record(run: Path, criterion: str) -> Path:
    return run / "judge" / f"{criterion}.json"


# ---------------- commands ----------------


def cmd_init(args: argparse.Namespace) -> int:
    run = Path(args.run).expanduser().resolve()
    contract_path = Path(args.contract).expanduser()
    try:
        contract = json.loads(contract_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ManualError(f"cannot read contract {contract_path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ManualError(f"invalid JSON in {contract_path}: {exc}") from exc
    fmt = int(args.format)
    problems = validate_contract(contract, fmt)
    if problems:
        raise ManualError("invalid contract: " + "; ".join(problems))
    keys = list(dict.fromkeys(normalize_key(key) for key in args.issue_key or []))
    gate_keys = list(dict.fromkeys(normalize_key(key) for key in args.gate_key or []))
    slack = parse_slack(args.slack)
    run.mkdir(parents=True, exist_ok=True)
    write_json(run / "contract.json", contract)
    meta = {
        "schema_version": SCHEMA_VERSION,
        "required": True,
        "format": fmt,
        "keys": keys,
        "gate_keys": gate_keys,
        "slack": slack,
        "owner": (args.owner or "").strip() or None,
        "created_at": utcnow(),
    }
    write_json(run / "meta.json", meta)
    for key in gate_keys:
        write_json(verify_state_root() / "by-key" / f"{key}.json", {"run": str(run)})
    print(f"verify-manual 초기화: {run}")
    if keys:
        print("발행 대상: " + ", ".join(keys))
    if gate_keys:
        print("게이트 키: " + ", ".join(gate_keys))
    return 0


def evidence_label(kind: Any) -> str:
    return EVIDENCE_LABELS.get(str(kind), str(kind))


def criterion_line(item: dict) -> str:
    return (
        f"{item.get('when')} → {item.get('then')} "
        f"(증거: {evidence_label(item.get('evidence'))})"
    )


def card_markdown(contract: dict, fmt: int = 1) -> str:
    guardrails = contract.get("guardrails") or []
    lines: list[str] = []
    if fmt == 2:
        lines += [f"**{contract.get('title') or ''}**", ""]
    lines += ["**목표**", "", str(contract.get("goal") or ""), ""]
    lines += ["**건드리지 않는 것**", ""]
    if guardrails:
        for guardrail in guardrails:
            source = str(guardrail.get("source") or "").strip()
            suffix = f" ({source})" if source else ""
            lines.append(f"- {guardrail.get('rule')}{suffix}")
    else:
        lines.append("- 없음")
    lines += ["", "**끝났다고 보는 기준과 확인 방법**", ""]
    for item in contract.get("acceptance") or []:
        lines.append(f"- {criterion_line(item)}")
    return "\n".join(lines) + "\n"


def card_html(contract: dict, fmt: int = 1) -> str:
    guardrails = contract.get("guardrails") or []
    items = []
    for guardrail in guardrails:
        source = html.escape(str(guardrail.get("source") or "").strip())
        suffix = f' <span class="muted">({source})</span>' if source else ""
        items.append(f"<li>{html.escape(str(guardrail.get('rule') or ''))}{suffix}</li>")
    if not items:
        items.append("<li>없음</li>")
    criteria = []
    for item in contract.get("acceptance") or []:
        criteria.append("<li>" + html.escape(criterion_line(item)) + "</li>")
    title = ""
    if fmt == 2:
        title = f"<h1>{html.escape(str(contract.get('title') or ''))}</h1>"
    return (
        '<section class="vm-card">'
        + title
        + "<h2>세 기준</h2>"
        "<h3>목표</h3>"
        f"<p>{html.escape(str(contract.get('goal') or ''))}</p>"
        "<h3>건드리지 않는 것</h3>"
        "<ul>" + "".join(items) + "</ul>"
        "<h3>끝났다고 보는 기준과 확인 방법</h3>"
        "<ol>" + "".join(criteria) + "</ol>"
        "</section>"
    )


def cmd_card(args: argparse.Namespace) -> int:
    run = Path(args.run).expanduser().resolve()
    contract = load_contract(run)
    fmt = run_format(run)
    if args.format == "html":
        sys.stdout.write(card_html(contract, fmt) + "\n")
    else:
        sys.stdout.write(card_markdown(contract, fmt))
    return 0


def image_suffix(source: Path, data: bytes) -> str:
    suffix = safe_suffix(source)
    if suffix:
        return suffix
    mime = image_mime(data)
    return {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}.get(mime or "", "")


def read_steps_file(path: Path) -> list[dict]:
    payload = read_json(path)
    if not isinstance(payload, list) or not payload:
        raise ManualError(f"--steps-file must be a non-empty JSON array: {path}")
    steps: list[dict] = []
    for index, entry in enumerate(payload, 1):
        if not isinstance(entry, dict):
            raise ManualError(f"--steps-file item {index} must be an object")
        text = entry.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ManualError(f"--steps-file item {index} has no text")
        screenshot = entry.get("screenshot")
        if screenshot is not None and not isinstance(screenshot, str):
            raise ManualError(f"--steps-file item {index} screenshot must be a string or null")
        caption = entry.get("caption")
        if caption is not None and not isinstance(caption, str):
            raise ManualError(f"--steps-file item {index} caption must be a string or null")
        local_only = entry.get("local_only", False)
        if not isinstance(local_only, bool):
            raise ManualError(f"--steps-file item {index} local_only must be a boolean")
        steps.append(
            {
                "text": text,
                "screenshot": screenshot,
                "caption": caption,
                "local_only": local_only,
                "marks": read_marks(entry.get("marks"), index),
            }
        )
    return steps


def read_marks(value: Any, index: int) -> list[dict]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ManualError(f"--steps-file item {index} marks must be an array")
    marks: list[dict] = []
    for number, mark in enumerate(value, 1):
        if not isinstance(mark, dict):
            raise ManualError(f"--steps-file item {index} mark {number} must be an object")
        box = mark.get("box")
        if not isinstance(box, (list, tuple)) or len(box) != 4:
            raise ManualError(
                f"--steps-file item {index} mark {number} box must be [x, y, w, h]"
            )
        values: list[float] = []
        for component in box:
            if isinstance(component, bool) or not isinstance(component, (int, float)):
                raise ManualError(
                    f"--steps-file item {index} mark {number} box must hold numbers"
                )
            if not 0 <= component <= 100:
                raise ManualError(
                    f"--steps-file item {index} mark {number} box value out of range: {component}"
                )
            values.append(component)
        text = mark.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ManualError(f"--steps-file item {index} mark {number} has no text")
        marks.append({"box": values, "text": mask_text(text)})
    return marks


def cmd_add(args: argparse.Namespace) -> int:
    run = Path(args.run).expanduser().resolve()
    contract = load_contract(run)
    find_criterion(contract, args.criterion)
    if args.kind not in EVIDENCE_KINDS:
        raise ManualError(f"unknown evidence kind: {args.kind}")
    if args.step and args.steps_file:
        raise ManualError("--step 와 --steps-file 중 하나만 쓴다")
    artifact = Path(args.artifact).expanduser()
    if not artifact.is_file():
        raise ManualError(f"artifact not found: {artifact}")
    data = artifact.read_bytes()
    if not data:
        raise ManualError(f"artifact is empty: {artifact}")
    if args.kind in TEXT_KINDS:
        text = data.decode("utf-8", errors="replace")
        stored = mask_text(text).encode("utf-8")
    else:
        stored = data
    filename = f"{args.criterion}-artifact{safe_suffix(artifact)}"
    evidence_dir = run / "evidence"
    evidence_dir.mkdir(parents=True, exist_ok=True)
    for stale in evidence_dir.glob(f"{args.criterion}-artifact.*"):
        if stale.name != filename and stale.is_file():
            stale.unlink()
    destination = evidence_dir / filename
    destination.write_bytes(stored)

    planned: list[tuple[str, bytes]] = []
    referenced: set[str] = set()
    steps: list[Any]
    if args.steps_file:
        steps = []
        for index, entry in enumerate(read_steps_file(Path(args.steps_file).expanduser()), 1):
            shot_rel: str | None = None
            shot_sha: str | None = None
            if entry["screenshot"]:
                source = Path(entry["screenshot"]).expanduser()
                if not source.is_file():
                    raise ManualError(f"단계 캡처를 찾을 수 없다: {source}")
                shot_bytes = source.read_bytes()
                if image_mime(shot_bytes) is None:
                    raise ManualError(
                        f"단계 캡처가 png/jpg/webp 가 아니다 (magic bytes 확인 실패): {source}"
                    )
                step_name = f"{args.criterion}-step{index}{image_suffix(source, shot_bytes)}"
                planned.append((step_name, shot_bytes))
                referenced.add(step_name)
                shot_rel = f"evidence/{step_name}"
                shot_sha = hashlib.sha256(shot_bytes).hexdigest()
            steps.append(
                {
                    "text": mask_text(entry["text"]),
                    "screenshot": shot_rel,
                    "sha256": shot_sha,
                    "caption": mask_text(entry["caption"]) if entry["caption"] is not None else None,
                    "local_only": entry["local_only"],
                    "marks": entry["marks"],
                }
            )
    else:
        steps = [mask_text(str(step)) for step in args.step or [] if str(step).strip()]
        if not steps:
            raise ManualError("add requires at least one --step or --steps-file")

    attachments: list[dict] = []
    for index, attach in enumerate(args.attach or [], 1):
        source = Path(attach).expanduser()
        if not source.is_file():
            raise ManualError(f"--attach 파일을 찾을 수 없다: {source}")
        raw = source.read_bytes()
        if not raw:
            raise ManualError(f"--attach 파일이 비어 있다: {source}")
        attach_stored = mask_text(raw.decode("utf-8", errors="replace")).encode("utf-8")
        attach_name = f"{args.criterion}-attach{index}{safe_suffix(source)}"
        planned.append((attach_name, attach_stored))
        referenced.add(attach_name)
        attachments.append(
            {
                "name": source.name,
                "path": f"evidence/{attach_name}",
                "sha256": hashlib.sha256(attach_stored).hexdigest(),
                "bytes": len(attach_stored),
            }
        )
    for planned_name, planned_bytes in planned:
        (evidence_dir / planned_name).write_bytes(planned_bytes)
    for stale in (
        list(evidence_dir.glob(f"{args.criterion}-step*"))
        + list(evidence_dir.glob(f"{args.criterion}-attach*"))
    ):
        if stale.is_file() and stale.name not in referenced:
            stale.unlink()

    record = {
        "criterion": args.criterion,
        "kind": args.kind,
        "artifact": str(destination.relative_to(run)),
        "steps": steps,
        "attachments": attachments,
        "expected": mask_text(args.expected),
        "actual": mask_text(args.actual),
        "collector": args.collector,
        "local_only": bool(args.local_only) or any(isinstance(step, dict) and step.get("local_only") for step in steps),
        "bytes": len(stored),
        "sha256": hashlib.sha256(stored).hexdigest(),
        "created_at": utcnow(),
    }
    write_json(criterion_record(run, args.criterion), record)
    stale_judge = judge_record(run, args.criterion)
    if stale_judge.exists():
        stale_judge.unlink()
    print(f"증거 기록: {destination}")
    return 0


def parse_verdict(output: str, criterion: str) -> str | None:
    verdict: str | None = None
    for match in VERDICT_RE.finditer(output):
        if match.group(1) == criterion:
            verdict = match.group(2)
    return verdict


def cmd_judge(args: argparse.Namespace) -> int:
    run = Path(args.run).expanduser().resolve()
    contract = load_contract(run)
    find_criterion(contract, args.criterion)
    output_path = Path(args.judge_output).expanduser()
    try:
        output = output_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise ManualError(f"cannot read judge output {output_path}: {exc}") from exc
    evidence_path = criterion_record(run, args.criterion)
    if not evidence_path.is_file():
        raise ManualError(f"증거 기록이 없다: add 를 먼저 실행해야 한다 ({evidence_path})")
    record = read_json(evidence_path)
    artifact_value = record.get("artifact") if isinstance(record, dict) else None
    if not isinstance(artifact_value, str) or not artifact_value.strip():
        raise ManualError(f"증거 기록에 artifact 경로가 없다 ({evidence_path})")
    artifact_path = (run / artifact_value).resolve()
    if not artifact_path.is_file():
        raise ManualError(f"증거 파일이 없다: {artifact_path}")
    stored_output = mask_text(output)
    verdict = parse_verdict(stored_output, args.criterion)
    write_json(
        judge_record(run, args.criterion),
        {
            "criterion": args.criterion,
            "output": stored_output,
            "verdict": verdict,
            "evidence_sha256": hashlib.sha256(evidence_path.read_bytes()).hexdigest(),
            "artifact_sha256": hashlib.sha256(artifact_path.read_bytes()).hexdigest(),
            "source": str(output_path),
            "created_at": utcnow(),
        },
    )
    if verdict is None:
        print(
            f"판정 줄 없음: criterion={args.criterion} 의 "
            f"`VM_VERDICT criterion={args.criterion} verdict=<pass|fail>` 줄이 없다",
            file=sys.stderr,
        )
        return 2
    print(f"판정 기록: {args.criterion} = {verdict}")
    return 0


def resolve_run_path(run: Path, value: Any) -> Path | None:
    if not isinstance(value, str) or not value.strip():
        return None
    path = (run / value).resolve()
    run_resolved = run.resolve()
    if path != run_resolved and run_resolved not in path.parents:
        return None
    return path


def check_criterion(run: Path, item: dict, fmt: int = 1) -> list[str]:
    cid = str(item.get("id"))
    expected_kind = str(item.get("evidence"))
    reasons: list[str] = []
    record_path = criterion_record(run, cid)
    if not record_path.is_file():
        return [f"기준 {cid}: 증거 기록이 없다 ({record_path})"]
    try:
        record = json.loads(record_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"기준 {cid}: 증거 기록을 읽을 수 없다 ({exc})"]
    if not isinstance(record, dict):
        return [f"기준 {cid}: 증거 기록이 객체가 아니다"]
    kind = record.get("kind")
    if kind != expected_kind:
        reasons.append(
            f"기준 {cid}: 증거 종류가 계약과 다르다 (기록={kind}, 계약={expected_kind})"
        )
    artifact_value = record.get("artifact")
    if not isinstance(artifact_value, str) or not artifact_value.strip():
        reasons.append(f"기준 {cid}: 증거 기록에 artifact 경로가 없다")
        artifact = None
    else:
        artifact = (run / artifact_value).resolve()
        run_resolved = run.resolve()
        if artifact != run_resolved and run_resolved not in artifact.parents:
            reasons.append(f"기준 {cid}: 증거 경로가 실행 디렉터리 밖을 가리킨다 ({artifact_value})")
            artifact = None
    artifact_bytes: bytes | None = None
    if artifact is not None:
        if not artifact.is_file():
            reasons.append(f"기준 {cid}: 증거 파일이 없다 ({artifact})")
        elif artifact.stat().st_size == 0:
            reasons.append(f"기준 {cid}: 증거 파일이 비어 있다 ({artifact})")
        else:
            artifact_bytes = artifact.read_bytes()
            stored_sha = record.get("sha256")
            if not isinstance(stored_sha, str) or not stored_sha.strip():
                reasons.append(f"기준 {cid}: 증거 기록에 해시가 없다")
            elif hashlib.sha256(artifact_bytes).hexdigest() != stored_sha:
                reasons.append(f"기준 {cid}: 증거 파일 해시가 기록과 다르다 (변조 의심)")
            if expected_kind == "screenshot" and image_mime(artifact_bytes[:16]) is None:
                reasons.append(
                    f"기준 {cid}: 스크린샷이 png/jpg/webp 가 아니다 (magic bytes 확인 실패)"
                )
    if fmt == 2:
        steps = record.get("steps") or []
        for index, step in enumerate(steps, 1):
            if not isinstance(step, dict):
                continue
            shot_value = step.get("screenshot")
            if not shot_value:
                continue
            shot_path = resolve_run_path(run, shot_value)
            if shot_path is None:
                reasons.append(
                    f"기준 {cid}: {index}번째 단계 캡처 경로가 실행 디렉터리 밖을 가리킨다"
                )
                continue
            if not shot_path.is_file():
                reasons.append(f"기준 {cid}: {index}번째 단계 캡처 파일이 없다 ({shot_value})")
                continue
            stored_sha = step.get("sha256")
            if not isinstance(stored_sha, str) or not stored_sha.strip():
                reasons.append(f"기준 {cid}: {index}번째 단계 캡처 기록에 해시가 없다")
            elif hashlib.sha256(shot_path.read_bytes()).hexdigest() != stored_sha:
                reasons.append(
                    f"기준 {cid}: {index}번째 단계 캡처 해시가 기록과 다르다 (변조 의심)"
                )
        for index, attachment in enumerate(record.get("attachments") or [], 1):
            if not isinstance(attachment, dict):
                continue
            attach_value = attachment.get("path")
            attach_path = resolve_run_path(run, attach_value)
            if attach_path is None:
                reasons.append(f"기준 {cid}: {index}번째 첨부 경로가 실행 디렉터리 밖을 가리킨다")
                continue
            if not attach_path.is_file():
                reasons.append(f"기준 {cid}: {index}번째 첨부 파일이 없다 ({attach_value})")
                continue
            stored_sha = attachment.get("sha256")
            if not isinstance(stored_sha, str) or not stored_sha.strip():
                reasons.append(f"기준 {cid}: {index}번째 첨부 기록에 해시가 없다")
            elif hashlib.sha256(attach_path.read_bytes()).hexdigest() != stored_sha:
                reasons.append(f"기준 {cid}: {index}번째 첨부 해시가 기록과 다르다 (변조 의심)")
        if item.get("screen", True) is not False:
            has_shot = any(
                isinstance(step, dict)
                and isinstance(step.get("screenshot"), str)
                and step["screenshot"].strip()
                for step in steps
            )
            if not has_shot:
                reasons.append(f"기준 {cid}: 화면 시나리오인데 단계 캡처가 없다")
    judge_path = judge_record(run, cid)
    if not judge_path.is_file():
        reasons.append(f"기준 {cid}: 판정 기록이 없다 ({judge_path})")
        return reasons
    try:
        judge = json.loads(judge_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        reasons.append(f"기준 {cid}: 판정 기록을 읽을 수 없다 ({exc})")
        return reasons
    evidence_sha = judge.get("evidence_sha256") if isinstance(judge, dict) else None
    artifact_sha = judge.get("artifact_sha256") if isinstance(judge, dict) else None
    if not isinstance(evidence_sha, str) or not evidence_sha.strip():
        reasons.append(f"기준 {cid}: 판정 기록에 증거 기록 해시가 없다")
    elif hashlib.sha256(record_path.read_bytes()).hexdigest() != evidence_sha:
        reasons.append(f"기준 {cid}: 판정 뒤에 증거 기록이 바뀌었다 (해시 불일치)")
    if not isinstance(artifact_sha, str) or not artifact_sha.strip():
        reasons.append(f"기준 {cid}: 판정 기록에 증거 파일 해시가 없다")
    elif artifact_bytes is not None and hashlib.sha256(artifact_bytes).hexdigest() != artifact_sha:
        reasons.append(f"기준 {cid}: 판정 뒤에 증거 파일이 바뀌었다 (해시 불일치)")
    output = judge.get("output") if isinstance(judge, dict) else None
    if not isinstance(output, str):
        reasons.append(f"기준 {cid}: 판정 출력이 기록되어 있지 않다")
        return reasons
    verdict = parse_verdict(output, cid)
    if verdict is None:
        reasons.append(
            f"기준 {cid}: 판정 출력에 VM_VERDICT 줄이 없다 "
            f"(VM_VERDICT criterion={cid} verdict=<pass|fail>)"
        )
    elif verdict != "pass":
        reasons.append(f"기준 {cid}: 판정이 pass 가 아니다 ({verdict})")
    return reasons


class CheckResult:
    def __init__(self) -> None:
        self.reasons: list[str] = []
        self.criteria = 0
        self.exception: dict | None = None


def evaluate_run(run: Path) -> CheckResult:
    """Read-only evaluation shared by check, publish, and the external gates."""
    result = CheckResult()
    fmt = run_format(run)
    contract: dict | None = None
    contract_path = run / "contract.json"
    if not contract_path.is_file():
        result.reasons.append(f"contract.json 이 없다 ({contract_path})")
    else:
        try:
            contract = json.loads(contract_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            result.reasons.append(f"contract.json 을 읽을 수 없다 ({exc})")
            contract = None
        if contract is not None:
            result.reasons.extend(validate_contract(contract, fmt))
            if isinstance(contract, dict):
                acceptance = contract.get("acceptance")
                if not isinstance(acceptance, list) or not acceptance:
                    result.reasons.append("acceptance 가 비어 있다")
                else:
                    result.criteria = len(acceptance)
    meta: dict | None = None
    meta_path = run / "meta.json"
    if not meta_path.is_file():
        result.reasons.append(f"meta.json 이 없다 ({meta_path})")
    else:
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            result.reasons.append(f"meta.json 을 읽을 수 없다 ({exc})")
            meta = None
        if meta is not None:
            if not isinstance(meta, dict) or meta.get("required") is not True:
                result.reasons.append("meta.json 이 유효하지 않다 (required: true)")
                meta = None
    if contract is not None and isinstance(contract.get("acceptance"), list):
        for item in contract["acceptance"]:
            if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"].strip():
                result.reasons.extend(check_criterion(run, item, fmt))
    if meta is not None and isinstance(meta.get("exception"), dict):
        result.exception = meta["exception"]
    return result


def exception_problems(run: Path, exception: Any) -> list[str]:
    """An exception counts only while its stored approval still verifies now.

    The approval is re-run on the stored copy, so a hand-written
    `meta.exception` or a copy edited after the fact does not open the gate."""
    if not isinstance(exception, dict):
        return ["meta.exception 가 객체가 아니다"]
    copy_value = exception.get("copy")
    if not isinstance(copy_value, str) or not copy_value.strip():
        return ["meta.exception 에 승인 사본 경로(copy)가 없다"]
    run_resolved = run.resolve()
    copy_path = (run / copy_value).resolve()
    if copy_path != run_resolved and run_resolved not in copy_path.parents:
        return [f"승인 사본 경로가 실행 디렉터리 밖을 가리킨다 ({copy_value})"]
    if not copy_path.is_file():
        return [f"승인 사본이 없다 ({copy_path})"]
    problems: list[str] = []
    stored_sha = exception.get("sha256")
    actual_sha = hashlib.sha256(copy_path.read_bytes()).hexdigest()
    if not isinstance(stored_sha, str) or not stored_sha.strip():
        problems.append("meta.exception 에 승인 사본 해시가 없다")
    elif actual_sha != stored_sha:
        problems.append("승인 사본 해시가 기록과 다르다 (변조 의심)")
    request_path = copy_path.parent / "request.json"
    if not request_path.is_file():
        problems.append(f"승인 사본 옆에 request.json 이 없다 ({request_path})")
    else:
        try:
            request = json.loads(request_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            problems.append(f"request.json 을 읽을 수 없다 ({exc})")
            request = None
        if request is not None:
            contract_run = (
                request.get("meta", {}).get("contract_run")
                if isinstance(request, dict) and isinstance(request.get("meta"), dict)
                else None
            )
            if not isinstance(contract_run, str) or not contract_run.strip():
                problems.append("request.json 에 meta.contract_run 이 없다")
            elif Path(contract_run).expanduser().resolve() != run_resolved:
                problems.append(
                    f"승인 요청이 다른 실행을 가리킨다 (contract_run={contract_run})"
                )
    try:
        code, stdout, stderr = approval_verdict(copy_path)
    except ManualError as exc:
        problems.append(str(exc))
    else:
        if code != 0:
            detail = (stdout + stderr).strip() or "no output"
            problems.append(f"approval.py verdict 가 지금 거부한다 (exit {code}): {detail}")
    return problems


def cmd_check(args: argparse.Namespace) -> int:
    run = Path(args.run).expanduser().resolve()
    result = evaluate_run(run)
    for reason in result.reasons:
        print(f"BLOCK: {reason}")
    if result.reasons and result.exception:
        problems = exception_problems(run, result.exception)
        if problems:
            for problem in problems:
                print(f"BLOCK: 예외 승인 기록이 유효하지 않다: {problem}")
        else:
            approved = result.exception.get("approved_at")
            print(f"예외 승인으로 통과: {result.exception.get('copy')} ({approved})")
            print(f"verify-manual: PASS (예외 승인, {len(result.reasons)}개 사유)")
            return 0
    if result.reasons:
        print(f"verify-manual: BLOCK ({len(result.reasons)}개 사유)")
        return 1
    print(f"verify-manual: PASS ({result.criteria}개 기준)")
    return 0


def approval_verdict(path: Path) -> tuple[int, str, str]:
    approval = Path(os.environ.get("VERIFY_MANUAL_APPROVAL") or DEFAULT_APPROVAL).expanduser()
    if not approval.is_file():
        raise ManualError(f"approval.py 를 찾을 수 없다: {approval}")
    completed = subprocess.run(
        [sys.executable, str(approval), "verdict", str(path)],
        capture_output=True,
        text=True,
    )
    return completed.returncode, completed.stdout, completed.stderr


def cmd_exception(args: argparse.Namespace) -> int:
    run = Path(args.run).expanduser().resolve()
    meta = load_meta(run)
    approval_path = Path(args.approval_result).expanduser()
    if not approval_path.is_file():
        raise ManualError(f"approval result not found: {approval_path}")
    code, stdout, stderr = approval_verdict(approval_path)
    if code != 0:
        detail = (stdout + stderr).strip()
        raise ManualError(f"approval verdict rejected ({code}): {detail or 'no output'}")
    request_path = approval_path.parent / "request.json"
    if not request_path.is_file():
        raise ManualError(f"승인 요청서(request.json)가 없다: {request_path}")
    request = read_json(request_path)
    contract_run = request.get("meta", {}).get("contract_run") if isinstance(request, dict) else None
    if not isinstance(contract_run, str) or not contract_run.strip():
        raise ManualError(f"request.json 에 meta.contract_run 이 없다: {request_path}")
    if Path(contract_run).expanduser().resolve() != run:
        raise ManualError(
            f"승인이 다른 실행을 가리킨다: contract_run={contract_run} (이 실행: {run})"
        )
    stored_dir = run / "exception"
    stored_dir.mkdir(parents=True, exist_ok=True)
    stored = stored_dir / "result.json"
    data = approval_path.read_bytes()
    stored.write_bytes(data)
    (stored_dir / "request.json").write_bytes(request_path.read_bytes())
    meta["exception"] = {
        "copy": str(stored.relative_to(run)),
        "sha256": hashlib.sha256(data).hexdigest(),
        "approved_at": utcnow(),
    }
    write_json(run / "meta.json", meta)
    print(f"예외 승인 기록: {stored}")
    return 0


# ---------------- page rendering ----------------


PAGE_CSS = """
:root{
--bg:#EDF1F7;--glow-1:#5C9CFF;--glow-2:#B9D4FF;--glow-3:#2B74E6;
--glass-hi:rgba(255,255,255,.72);--glass-lo:rgba(255,255,255,.50);--tint:rgba(255,255,255,0);
--bar-hi:rgba(255,255,255,.72);--bar-lo:rgba(255,255,255,.50);--bar-tint:rgba(255,255,255,.35);
--part-hi:rgba(255,255,255,.66);--part-lo:rgba(255,255,255,.30);
--read-hi:rgba(255,255,255,.76);--read-lo:rgba(255,255,255,.70);--read-tint:rgba(255,255,255,0);
--edge:rgba(255,255,255,.8);--edge-top:#FFFFFF;
--shadow:0 20px 50px rgba(25,31,40,.10);--part-shadow:0 2px 10px rgba(25,31,40,.06);
--sel-shadow:0 12px 28px rgba(25,31,40,.16);--pri-shadow:0 8px 22px rgba(25,31,40,.22);
--ink:#191F28;--body:#333D4B;--muted:#4E5968;--accent:#191F28;--accent-ink:#191F28;
--accent-fill:#191F28;--accent-soft:rgba(25,31,40,.08);--req:#A63F00;--err:#B00E28;
--line:rgba(25,31,40,.12);--blur:22px;
}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){
--bg:#0A0D14;--glow-1:#1D56C4;--glow-2:#0F2A5E;--glow-3:#3C82F0;
--glass-hi:rgba(255,255,255,.12);--glass-lo:rgba(255,255,255,.04);--tint:rgba(0,0,0,.60);
--bar-hi:rgba(255,255,255,.12);--bar-lo:rgba(255,255,255,.04);--bar-tint:rgba(0,0,0,.6);
--part-hi:rgba(255,255,255,.10);--part-lo:rgba(255,255,255,.03);
--read-hi:rgba(255,255,255,.12);--read-lo:rgba(255,255,255,.04);--read-tint:rgba(0,0,0,.70);
--edge:rgba(255,255,255,.14);--edge-top:rgba(255,255,255,.3);
--shadow:0 20px 50px rgba(0,0,0,.5);--part-shadow:0 2px 10px rgba(0,0,0,.25);
--sel-shadow:0 12px 28px rgba(0,0,0,.45);--pri-shadow:0 8px 22px rgba(0,0,0,.4);
--ink:#FFFFFF;--body:#C9CDD4;--muted:#A3A8B2;--accent:#FFFFFF;--accent-ink:#FFFFFF;
--accent-fill:#FFFFFF;--accent-soft:rgba(255,255,255,.1);--req:#FFBB2F;--err:#FF8A94;
--line:rgba(255,255,255,.12);
}}
:root[data-theme="dark"]{
--bg:#0A0D14;--glow-1:#1D56C4;--glow-2:#0F2A5E;--glow-3:#3C82F0;
--glass-hi:rgba(255,255,255,.12);--glass-lo:rgba(255,255,255,.04);--tint:rgba(0,0,0,.60);
--bar-hi:rgba(255,255,255,.12);--bar-lo:rgba(255,255,255,.04);--bar-tint:rgba(0,0,0,.6);
--part-hi:rgba(255,255,255,.10);--part-lo:rgba(255,255,255,.03);
--read-hi:rgba(255,255,255,.12);--read-lo:rgba(255,255,255,.04);--read-tint:rgba(0,0,0,.70);
--edge:rgba(255,255,255,.14);--edge-top:rgba(255,255,255,.3);
--shadow:0 20px 50px rgba(0,0,0,.5);--part-shadow:0 2px 10px rgba(0,0,0,.25);
--sel-shadow:0 12px 28px rgba(0,0,0,.45);--pri-shadow:0 8px 22px rgba(0,0,0,.4);
--ink:#FFFFFF;--body:#C9CDD4;--muted:#A3A8B2;--accent:#FFFFFF;--accent-ink:#FFFFFF;
--accent-fill:#FFFFFF;--accent-soft:rgba(255,255,255,.1);--req:#FFBB2F;--err:#FF8A94;
--line:rgba(255,255,255,.12);
}
@media (prefers-reduced-transparency:reduce){:root{--glass-hi:#FFFFFF;--glass-lo:#F2F4F6;--read-hi:#FFFFFF;--read-lo:#F2F4F6;--part-hi:#FFFFFF;--part-lo:#F2F4F6}:root[data-theme="dark"]{--glass-hi:#1C1F28;--glass-lo:#2A2B31;--read-hi:#1C1F28;--read-lo:#2A2B31;--part-hi:#1C1F28;--part-lo:#2A2B31}@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){--glass-hi:#1C1F28;--glass-lo:#2A2B31;--read-hi:#1C1F28;--read-lo:#2A2B31;--part-hi:#1C1F28;--part-lo:#2A2B31}}}
@supports not ((backdrop-filter:blur(1px)) or (-webkit-backdrop-filter:blur(1px))){:root{--glass-hi:#FFFFFF;--glass-lo:#F2F4F6;--read-hi:#FFFFFF;--read-lo:#F2F4F6;--part-hi:#FFFFFF;--part-lo:#F2F4F6}:root[data-theme="dark"]{--glass-hi:#1C1F28;--glass-lo:#2A2B31;--read-hi:#1C1F28;--read-lo:#2A2B31;--part-hi:#1C1F28;--part-lo:#2A2B31}@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){--glass-hi:#1C1F28;--glass-lo:#2A2B31;--read-hi:#1C1F28;--read-lo:#2A2B31;--part-hi:#1C1F28;--part-lo:#2A2B31}}}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%;text-size-adjust:100%}
body{margin:0;min-height:100vh;min-height:100dvh;background:var(--bg);color:var(--body);
font-family:-apple-system,"Apple SD Gothic Neo","Noto Sans KR",sans-serif;
font-size:17px;line-height:30px;word-break:keep-all;overflow-wrap:break-word;
font-variant-numeric:tabular-nums}
.bg{position:fixed;inset:0;z-index:-1;background:
radial-gradient(circle at 12% 10%,var(--glow-1),transparent 42%),
radial-gradient(circle at 90% 28%,var(--glow-2),transparent 40%),
radial-gradient(circle at 62% 98%,var(--glow-3),transparent 38%),
radial-gradient(circle at 26% 70%,var(--glow-1),transparent 44%),
var(--bg)}
a{color:var(--accent-ink);text-decoration:underline}
h1{font-size:26px;line-height:35px;font-weight:700;color:var(--ink);margin:0 0 8px}
h2{font-size:20px;line-height:29px;font-weight:700;color:var(--ink);margin:32px 0 12px}
h3{font-size:15px;line-height:22.5px;font-weight:700;color:var(--ink);margin:24px 0 8px}
p{margin:12px 0}
ul,ol{margin:12px 0;padding-left:24px}
li{margin:4px 0}
.read{max-width:41rem;margin:0 auto;padding:40px 24px}
.glass-read{background:linear-gradient(150deg,var(--read-hi),var(--read-lo)),linear-gradient(var(--read-tint),var(--read-tint));
-webkit-backdrop-filter:blur(var(--blur)) saturate(170%);backdrop-filter:blur(var(--blur)) saturate(170%);
box-shadow:inset 0 1px 0 var(--edge-top),inset 0 0 0 1px var(--edge),var(--shadow);border-radius:20px}
.glass-part{background:linear-gradient(150deg,var(--part-hi),var(--part-lo));
-webkit-backdrop-filter:blur(10px) saturate(170%);backdrop-filter:blur(10px) saturate(170%);
box-shadow:inset 0 1px 0 var(--edge-top),inset 0 0 0 1px var(--edge),var(--part-shadow);border-radius:12px}
.muted{color:var(--muted);font-size:13px;line-height:19.5px}
.vm-card{padding:24px;border-radius:20px;background:linear-gradient(150deg,var(--glass-hi),var(--glass-lo)),linear-gradient(var(--tint),var(--tint));
-webkit-backdrop-filter:blur(var(--blur)) saturate(170%);backdrop-filter:blur(var(--blur)) saturate(170%);
box-shadow:inset 0 1px 0 var(--edge-top),inset 0 0 0 1px var(--edge),var(--shadow);margin:24px 0}
.criterion{margin:32px 0;padding:24px;border-radius:20px;background:linear-gradient(150deg,var(--glass-hi),var(--glass-lo)),linear-gradient(var(--tint),var(--tint));
-webkit-backdrop-filter:blur(var(--blur)) saturate(170%);backdrop-filter:blur(var(--blur)) saturate(170%);
box-shadow:inset 0 1px 0 var(--edge-top),inset 0 0 0 1px var(--edge),var(--shadow)}
.criterion ol{margin:8px 0 16px}
.criterion img{display:block;max-width:100%;height:auto;border-radius:12px;margin:12px 0}
pre{margin:16px 0;padding:12px 16px;border-radius:12px;background:linear-gradient(150deg,var(--part-hi),var(--part-lo));
box-shadow:inset 0 1px 0 var(--edge-top),inset 0 0 0 1px var(--edge),var(--part-shadow);
font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:13px;line-height:20.8px;
white-space:pre;overflow-x:auto}
.local{margin:16px 0;padding:12px 16px;border-radius:12px;background:linear-gradient(150deg,var(--part-hi),var(--part-lo));
box-shadow:inset 0 1px 0 var(--edge-top),inset 0 0 0 1px var(--edge),var(--part-shadow);color:var(--req)}
.facts{display:grid;grid-template-columns:minmax(0,1fr);gap:8px;margin:12px 0}
.facts div{padding:12px 16px;border-radius:12px;background:linear-gradient(150deg,var(--part-hi),var(--part-lo));
box-shadow:inset 0 1px 0 var(--edge-top),inset 0 0 0 1px var(--edge),var(--part-shadow)}
.facts b{color:var(--ink)}
.tw{overflow-x:auto;margin:16px 0;border-radius:12px;background:linear-gradient(150deg,var(--part-hi),var(--part-lo));
box-shadow:inset 0 1px 0 var(--edge-top),inset 0 0 0 1px var(--edge),var(--part-shadow)}
table{width:100%;border-collapse:collapse;font-size:15px;line-height:22.5px}
th{font-weight:600;color:var(--ink);text-align:left}
th,td{padding:8px 12px;border-bottom:1px solid var(--line);vertical-align:top}
th:first-child,td:first-child{min-width:10em}
th:nth-child(2),td:nth-child(2){min-width:18em}
tr:last-child td{border-bottom:0}
.theme{position:fixed;top:16px;right:16px;width:40px;height:40px;border:0;padding:0;border-radius:20px;
display:flex;align-items:center;justify-content:center;color:var(--ink);cursor:pointer;
background:linear-gradient(150deg,var(--bar-hi),var(--bar-lo)),linear-gradient(var(--bar-tint),var(--bar-tint));
-webkit-backdrop-filter:blur(32px) saturate(170%);backdrop-filter:blur(32px) saturate(170%);
box-shadow:inset 0 1px 0 var(--edge-top),inset 0 0 0 1px var(--edge),var(--shadow)}
.theme .sun{display:none}
:root[data-theme="dark"] .theme .sun{display:block}
:root[data-theme="dark"] .theme .moon{display:none}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]) .theme .sun{display:block}:root:not([data-theme="light"]) .theme .moon{display:none}}
@media (hover:none){.theme{width:44px;height:44px}}
@media (max-width:767px){.read{padding:20px 16px}.vm-card,.criterion{padding:20px}}
.hint{position:fixed;right:16px;bottom:16px;padding:8px 12px;border-radius:12px;font-size:13px;color:var(--muted);
background:linear-gradient(150deg,var(--bar-hi),var(--bar-lo)),linear-gradient(var(--bar-tint),var(--bar-tint));
-webkit-backdrop-filter:blur(32px) saturate(170%);backdrop-filter:blur(32px) saturate(170%);
box-shadow:inset 0 1px 0 var(--edge-top),inset 0 0 0 1px var(--edge),var(--shadow);cursor:pointer}
.scrim{position:fixed;inset:0;display:none;align-items:center;justify-content:center;background:rgba(10,13,20,.35);padding:16px}
.scrim.open{display:flex}
.keylist{width:min(28rem,100%);max-height:calc(100dvh - 32px);overflow-y:auto;padding:24px;border-radius:20px;
background:color-mix(in srgb,var(--bg) 90%,transparent);box-shadow:inset 0 1px 0 var(--edge-top),inset 0 0 0 1px var(--edge),var(--shadow)}
.keylist h2{margin-top:0}
.cover{padding:24px;margin:0 0 32px;border-radius:20px;background:linear-gradient(150deg,var(--glass-hi),var(--glass-lo)),linear-gradient(var(--tint),var(--tint));
-webkit-backdrop-filter:blur(var(--blur)) saturate(170%);backdrop-filter:blur(var(--blur)) saturate(170%);
box-shadow:inset 0 1px 0 var(--edge-top),inset 0 0 0 1px var(--edge),var(--shadow)}
.cover .label{margin:0 0 24px;font-size:13px;line-height:19.5px;font-weight:600;color:var(--muted)}
.cover h1{margin:0;font-size:40px;line-height:48px;font-weight:800;letter-spacing:-0.5px}
.cover .sub{margin:4px 0 32px;font-size:28px;line-height:36px;font-weight:700;color:var(--muted)}
.cover .cover-list{list-style:none;margin:0 0 32px;padding:0}
.cover .cover-list li{margin:0 0 4px;font-size:15px;line-height:22.5px;color:var(--body)}
.cover .facts-line{margin:0 0 8px;font-size:13px;line-height:19.5px;color:var(--muted)}
.cover .result{margin:0;font-size:20px;line-height:29px;font-weight:700;color:var(--ink)}
@media (max-width:767px){.cover h1{font-size:32px;line-height:40px}.cover .sub{font-size:24px;line-height:32px}}
.toc{margin:0 0 32px}
.order table{table-layout:fixed;width:100%}
.order th:nth-child(1),.order td:nth-child(1){width:48px;white-space:nowrap}
.order th:nth-child(2),.order td:nth-child(2){width:36%}
.order th:nth-child(4),.order td:nth-child(4){width:64px;white-space:nowrap}
.story{margin:0 0 16px}
.story p{margin:0 0 12px}
.steps{list-style:none;margin:16px 0;padding:0}
.step{margin:0 0 16px;padding:16px;border-radius:12px;
background:linear-gradient(150deg,var(--part-hi),var(--part-lo));
box-shadow:inset 0 1px 0 var(--edge-top),inset 0 0 0 1px var(--edge),var(--part-shadow)}
.step-no{display:inline-block;min-width:24px;height:24px;line-height:24px;border-radius:12px;text-align:center;
font-size:13px;font-weight:700;color:var(--accent-ink);background:var(--accent-soft);margin:0 8px 8px 0}
.step p{margin:0}
.step figure{margin:12px 0 0;display:flex;flex-direction:column;align-items:center}
.step img{display:block;width:100%;max-width:320px;height:auto;border-radius:12px;box-shadow:var(--part-shadow)}
.step figcaption{margin:8px 0 0;text-align:center;font-size:13px;line-height:19.5px;color:var(--muted)}
.result-box{margin:16px 0;padding:16px;border-radius:12px;
background:linear-gradient(150deg,var(--part-hi),var(--part-lo));
box-shadow:inset 0 1px 0 var(--edge-top),inset 0 0 0 1px var(--edge),var(--part-shadow)}
.result-box p{margin:0 0 8px}
.badge{display:inline-block;margin:8px 0 0;padding:4px 12px;border-radius:12px;font-size:13px;line-height:19.5px;font-weight:700}
.badge-pass{color:var(--accent-ink);background:var(--accent-soft)}
.badge-fail{color:var(--err);background:rgba(176,14,40,.10)}
.badge-none{color:var(--muted);background:var(--accent-soft)}
details{margin:16px 0;padding:12px 16px;border-radius:12px;
background:linear-gradient(150deg,var(--part-hi),var(--part-lo));
box-shadow:inset 0 1px 0 var(--edge-top),inset 0 0 0 1px var(--edge),var(--part-shadow)}
summary{cursor:pointer;font-weight:600;color:var(--ink)}
.evidence h4{margin:16px 0 8px;font-size:13px;line-height:19.5px;font-weight:700;color:var(--ink)}
.evidence pre{margin:8px 0}
.footer{margin:32px 0 0}
@media (prefers-reduced-motion:reduce){*{transition:none !important;animation:none !important}}
"""

THEME_BOOT = """<script>
(function(){var m=document.cookie.match(/(?:^|; )html-theme=(light|dark)/),v=m?m[1]:null;
try{v=v||localStorage.getItem('html-theme')}catch(e){}
if(v==='light'||v==='dark')document.documentElement.dataset.theme=v;})();
</script>"""

PAGE_JS = """<script>
(function(){
const root=document.documentElement,tbtn=document.getElementById('theme');
function isDark(){return root.dataset.theme?root.dataset.theme==='dark':matchMedia('(prefers-color-scheme: dark)').matches}
function label(){tbtn.setAttribute('aria-label',isDark()?'라이트 모드로':'다크 모드로')}
function toggleTheme(){const v=isDark()?'light':'dark';root.dataset.theme=v;
document.cookie='html-theme='+v+'; path=/; max-age=31536000; SameSite=Lax';
try{localStorage.setItem('html-theme',v)}catch(e){}label();}
tbtn.addEventListener('click',toggleTheme);label();
const scrim=document.getElementById('scrim');
function keys(open){scrim.classList.toggle('open',open===undefined?!scrim.classList.contains('open'):open);}
document.addEventListener('keydown',e=>{
if(e.isComposing)return;
const inField=e.target.closest&&e.target.closest('textarea,input');
if(e.code==='Escape'){if(scrim.classList.contains('open'))keys(false);else if(inField)e.target.blur();return;}
if(inField||e.metaKey||e.ctrlKey||e.altKey)return;
if(e.code==='Slash'&&e.shiftKey){e.preventDefault();keys();return;}
if(scrim.classList.contains('open'))return;
if(e.code==='KeyT')toggleTheme();
});
document.querySelector('.hint').addEventListener('click',()=>keys(true));
scrim.addEventListener('click',e=>{if(e.target===scrim)keys(false)});
})();
</script>"""


def page_shell(title: str, body: str, light: bool = False) -> str:
    html_tag = '<html lang="ko" data-theme="light">' if light else '<html lang="ko">'
    return (
        "<!doctype html>\n"
        + html_tag
        + "<head><meta charset=\"utf-8\">\n"
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{html.escape(title)}</title>\n"
        + THEME_BOOT
        + "<style>"
        + PAGE_CSS
        + "</style></head><body>"
        + '<div class="bg" aria-hidden="true"></div>'
        + '<button id="theme" class="theme" type="button" aria-label="다크 모드로">'
        + '<svg class="moon" width="20" height="20" viewBox="0 0 24 24" aria-hidden="true">'
        + '<path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8Z" fill="none" stroke="currentColor" stroke-width="1.6"/></svg>'
        + '<svg class="sun" width="20" height="20" viewBox="0 0 24 24" aria-hidden="true">'
        + '<circle cx="12" cy="12" r="4" fill="none" stroke="currentColor" stroke-width="1.6"/>'
        + '<path d="M12 2v2M12 20v2M2 12h2M20 12h2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M19.1 4.9l-1.4 1.4M6.3 17.7l-1.4 1.4" fill="none" stroke="currentColor" stroke-width="1.6"/></svg>'
        + "</button>"
        + body
        + '<div class="hint" role="button" tabindex="0">? 키 목록 · T 테마</div>'
        + '<div class="scrim" id="scrim"><div class="keylist"><h2>키 목록</h2>'
        + "<p>? 열기와 닫기<br>Esc 닫기<br>T 테마 바꾸기</p></div></div>"
        + PAGE_JS
        + "</body></html>\n"
    )


def read_record(run: Path, criterion: str) -> dict | None:
    path = criterion_record(run, criterion)
    if not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def read_judge(run: Path, criterion: str) -> dict | None:
    path = judge_record(run, criterion)
    if not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def render_evidence(run: Path, item: dict, include_local: bool) -> str:
    cid = str(item.get("id"))
    record = read_record(run, cid)
    if record is None:
        return '<p class="muted">증거 기록 없음</p>'
    kind = record.get("kind")
    artifact_value = record.get("artifact")
    if not isinstance(artifact_value, str):
        return '<p class="muted">증거 경로 없음</p>'
    artifact = (run / artifact_value).resolve()
    if record.get("local_only") and not include_local:
        return (
            '<div class="local">로컬 전용 캡처: '
            f"<code>{html.escape(str(artifact))}</code></div>"
        )
    if not artifact.is_file():
        return '<p class="muted">증거 파일 없음</p>'
    data = artifact.read_bytes()
    if kind == "screenshot":
        mime = image_mime(data)
        if mime is None:
            return '<p class="muted">이미지 형식을 읽을 수 없음</p>'
        encoded = base64.b64encode(data).decode("ascii")
        return (
            f'<img alt="{html.escape(cid)} 증거 캡처" '
            f'src="data:{mime};base64,{encoded}">'
        )
    text = mask_text(data.decode("utf-8", errors="replace"))
    return f"<pre>{html.escape(text)}</pre>"


def render_criterion(run: Path, item: dict, include_local: bool) -> str:
    cid = str(item.get("id"))
    record = read_record(run, cid) or {}
    judge = read_judge(run, cid) or {}
    steps = record.get("steps") or []
    step_items = "".join(
        f"<li>{html.escape(mask_text(str(step)))}</li>" for step in steps
    )
    if not step_items:
        step_items = "<li>기록 없음</li>"
    verdict = judge.get("verdict")
    verdict_label = "pass" if verdict == "pass" else ("fail" if verdict == "fail" else "미판정")
    output = judge.get("output")
    excerpt = ""
    if isinstance(output, str) and output.strip():
        trimmed = mask_text(output.strip())
        if len(trimmed) > 800:
            trimmed = trimmed[:800] + "\n…"
        excerpt = f"<pre>{html.escape(trimmed)}</pre>"
    else:
        excerpt = '<p class="muted">판정 기록 없음</p>'
    minutes = item.get("reproduce_minutes")
    reproduce = f"{minutes}분" if isinstance(minutes, int) and not isinstance(minutes, bool) else "기록 없음"
    return (
        '<section class="criterion">'
        f"<h2>{html.escape(cid)}. {html.escape(str(item.get('when') or ''))}</h2>"
        "<h3>순서</h3>"
        f"<ol>{step_items}</ol>"
        "<h3>증거</h3>"
        + render_evidence(run, item, include_local)
        + '<div class="facts">'
        + f"<div><b>기대</b><br>{html.escape(mask_text(str(record.get('expected') or '기록 없음')))}</div>"
        + f"<div><b>실제</b><br>{html.escape(mask_text(str(record.get('actual') or '기록 없음')))}</div>"
        + f"<div><b>수집</b><br>{html.escape(str(record.get('collector') or '기록 없음'))}</div>"
        + "</div>"
        "<h3>판정</h3>"
        f"<p><b>{html.escape(verdict_label)}</b></p>"
        + excerpt
        + f'<p class="muted">직접 재현: {html.escape(reproduce)}</p>'
        + "</section>"
    )


def render_summary(run: Path, contract: dict) -> str:
    rows = []
    for item in contract.get("acceptance") or []:
        cid = str(item.get("id"))
        judge = read_judge(run, cid) or {}
        verdict = judge.get("verdict")
        label = "pass" if verdict == "pass" else ("fail" if verdict == "fail" else "미판정")
        rows.append(
            "<tr>"
            f"<td>{html.escape(cid)}</td>"
            f"<td>{html.escape(str(item.get('when') or ''))} → {html.escape(str(item.get('then') or ''))}</td>"
            f"<td>{html.escape(evidence_label(item.get('evidence')))}</td>"
            f"<td>{html.escape(label)}</td>"
            "</tr>"
        )
    return (
        '<h2>요약</h2><div class="tw"><table><thead><tr>'
        "<th>기준</th><th>무엇을 하면 무엇이 보인다</th><th>증거</th><th>판정</th>"
        "</tr></thead><tbody>" + "".join(rows) + "</tbody></table></div>"
    )


def render_page(run: Path, contract: dict, include_local: bool) -> str:
    body = (
        '<main class="read glass-read">'
        "<h1>완료 검증 매뉴얼</h1>"
        '<p class="muted">이 매뉴얼은 계약의 세 기준과 실제로 남은 증거, 판정을 한 장에 모은 것이다.</p>'
        + card_html(contract)
        + "".join(
            render_criterion(run, item, include_local)
            for item in contract.get("acceptance") or []
            if isinstance(item, dict)
        )
        + render_summary(run, contract)
        + "</main>"
    )
    return page_shell("완료 검증 매뉴얼", body)


def kst_date() -> str:
    return datetime.now(timezone(timedelta(hours=9))).strftime("%Y-%m-%d")


def verdict_label(verdict: Any) -> str:
    if verdict == "pass":
        return "통과"
    if verdict == "fail":
        return "실패"
    return "미판정"


def verdict_chip(verdict: Any) -> str:
    kind = "pass" if verdict == "pass" else ("fail" if verdict == "fail" else "na")
    return f'<span class="chip {kind}">{verdict_label(verdict)}</span>'


FORMAT2_CSS = """
:root{--bg:#FFFFFF;--sub:#F9FAFB;--grey:#F2F4F6;--line:#E5E8EB;--frame:#D1D6DB;
--ink:#191F28;--strong:#333D4B;--body:#4E5968;--meta:#6B7684;
--accent:#1B64DA;--accent-soft:#E8F3FF;
--pass:#027648;--pass-soft:#F0FAF6;--fail:#D22030;--fail-soft:#FFEEEE;--na-line:#B0B8C1;
--font:-apple-system,BlinkMacSystemFont,"Apple SD Gothic Neo","Noto Sans KR","Malgun Gothic",sans-serif;
--mono:ui-monospace,"SF Mono",Menlo,"Apple SD Gothic Neo",monospace;color-scheme:light}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%;text-size-adjust:100%}
html,body{margin:0;background:var(--bg);color:var(--strong)}
body{font-family:var(--font);font-size:17px;line-height:1.75;word-break:keep-all;-webkit-font-smoothing:antialiased}
.wrap{max-width:1200px;margin:0 auto;padding:0 64px}
.cover{min-height:820px;display:grid;grid-template-columns:minmax(0,1fr) 420px;gap:48px;align-items:start;
  padding-top:72px;padding-bottom:64px;border-bottom:1px solid var(--line)}
.cover .meta{font-size:15px;color:var(--meta);margin:0 0 40px}
.cover h1{margin:0;font-size:56px;line-height:1.2;letter-spacing:-0.03em;color:var(--ink);font-weight:700}
.cover h1 .sub{display:block;color:var(--accent)}
.cover .toc{list-style:none;padding:0;margin:48px 0 0;font-size:17px;color:var(--body)}
.cover .toc li{display:flex;gap:16px;padding:10px 0;border-top:1px solid var(--line);max-width:520px}
.cover .toc li:last-child{border-bottom:1px solid var(--line)}
.cover .toc b{color:var(--ink);font-weight:600;min-width:20px}
.cover .tag{display:inline-block;margin-top:40px;padding:8px 16px;border:1.5px solid var(--ink);border-radius:8px;
  font-size:15px;font-weight:600;color:var(--ink)}
.route{width:100%;height:auto;margin-top:120px}
.route .path{fill:none;stroke:var(--frame);stroke-width:2}
.route .done{fill:none;stroke:var(--accent);stroke-width:3;stroke-linecap:round}
.route .node{fill:var(--bg);stroke:var(--accent);stroke-width:3}
.route .num{font:600 18px var(--font);fill:var(--accent);text-anchor:middle;dominant-baseline:central}
.route .lbl{font:500 15px var(--font);fill:var(--strong)}
.chapter{padding:96px 0 32px}
.chapter h2{margin:0 0 32px;font-size:36px;line-height:1.35;letter-spacing:-0.02em;color:var(--ink);font-weight:700}
.chapter h2 .no{color:var(--accent);margin-right:14px}
.ba{display:grid;grid-template-columns:1fr 1fr;gap:24px}
.ba > div{background:var(--sub);border-radius:16px;padding:28px 32px}
.ba h3,.keep h3{margin:0 0 8px;font-size:15px;font-weight:600;color:var(--meta)}
.ba p{margin:0;color:var(--strong)}
.keep{margin-top:40px}
.keep ul{margin:0;padding-left:22px;color:var(--body)}
.overview{width:100%;border-collapse:collapse;font-size:16px}
.overview th{text-align:left;font-size:14px;font-weight:600;color:var(--meta);padding:0 16px 12px 0;border-bottom:1.5px solid var(--ink)}
.overview td{padding:18px 16px 18px 0;border-bottom:1px solid var(--line);vertical-align:top;color:var(--body)}
.overview td:first-child{font-weight:600;color:var(--ink);width:56px}
.overview td.t{color:var(--ink);font-weight:600;width:30%}
.chip{display:inline-block;padding:2px 12px;border-radius:999px;font-size:14px;font-weight:600;line-height:24px;white-space:nowrap}
.chip.pass{background:var(--pass-soft);color:var(--pass)}
.chip.fail{background:var(--fail-soft);color:var(--fail)}
.chip.na{background:none;border:1px dashed var(--na-line);color:var(--body);line-height:22px}
.result.failed > div + div{background:var(--fail-soft)}
.result.failed > div + div p{color:var(--fail);font-weight:600}
.att{margin:0;padding:12px 20px 16px;list-style:none;font-size:15px;color:var(--body);border-top:1px solid var(--line)}
.att li{padding:4px 0}
.att b{font-weight:600;color:var(--strong)}
.sc-head{display:flex;align-items:center;gap:16px;margin-bottom:8px}
.sc-head h2{margin:0}
.lead{font-size:19px;color:var(--body);margin:0 0 40px;max-width:760px}
.step{padding:40px 0;border-top:1px solid var(--line)}
.step.a{display:grid;grid-template-columns:380px minmax(0,1fr);gap:48px;align-items:start}
.step.b{display:block}
.step.b .txt{margin-bottom:20px;max-width:760px}
.slabel{margin:0 0 6px;font-size:15px;font-weight:600;color:var(--accent)}
.inst{margin:0;font-size:21px;line-height:1.6;color:var(--ink);font-weight:600}
.step figure{margin:0}
.shot{position:relative;display:block;width:380px}
.shot img{display:block;width:100%;height:auto;border:1px solid var(--line);border-radius:16px;box-shadow:0 2px 10px rgba(25,31,40,.06)}
.zt{position:absolute;opacity:0;pointer-events:none}
.zoom{display:block;cursor:zoom-in}
.zoom:hover .shot img{box-shadow:0 6px 22px rgba(25,31,40,.16)}
.zt:focus-visible + .zoom .shot img{outline:3px solid var(--accent);outline-offset:3px}
.zhint{position:absolute;right:10px;bottom:10px;display:inline-flex;align-items:center;gap:6px;padding:6px 10px;
  border-radius:999px;background:rgba(25,31,40,.78);color:#FFFFFF;font-size:13px;font-weight:600;line-height:1;pointer-events:none}
.zhint .zout{display:none}
.zt:checked + .zoom{position:fixed;inset:0;z-index:100;display:flex;flex-direction:column;align-items:center;justify-content:center;
  padding:32px 24px 72px;background:rgba(25,31,40,.9);cursor:zoom-out;overflow:auto}
.zt:checked + .zoom .shot{display:inline-block;width:auto;max-width:none}
.zt:checked + .zoom .shot img{width:auto;max-width:min(1440px,calc(100vw - 48px));max-height:calc(100vh - 104px);border-radius:12px;box-shadow:0 12px 48px rgba(0,0,0,.35)}
.zt:checked + .zoom .zhint{position:fixed;right:auto;left:50%;bottom:24px;transform:translateX(-50%);padding:10px 16px;font-size:14px;background:rgba(255,255,255,.14)}
.zt:checked + .zoom .zhint .zin{display:none}
.zt:checked + .zoom .zhint .zout{display:inline}
html:has(.zt:checked){overflow:hidden}
.pin{display:inline-flex;align-items:center;justify-content:center;width:30px;height:30px;border-radius:50%;
  background:var(--accent);color:#FFFFFF;font-size:15px;font-weight:700;line-height:1;box-shadow:0 0 0 3px #FFFFFF}
.shot .pin{position:absolute;transform:translate(-50%,-50%)}
.shot .box{position:absolute;border:2.5px solid var(--accent);border-radius:10px;box-shadow:0 0 0 2px rgba(255,255,255,.9)}
.pin.s{width:26px;height:26px;font-size:14px;box-shadow:none;flex:none;margin-top:2px}
.notes{list-style:none;margin:24px 0 0;padding:0}
.notes li{display:flex;gap:14px;padding:12px 0;border-top:1px solid var(--line);font-size:17px;color:var(--strong)}
.step figcaption{margin-top:10px;font-size:14px;color:var(--meta);text-align:center;width:380px}
.ph{width:380px;border:1.5px dashed var(--frame);border-radius:16px;padding:20px;font-size:14px;color:var(--meta);line-height:1.6}
.result{display:grid;grid-template-columns:1fr 1fr;gap:0;margin-top:16px;border:1px solid var(--line);border-radius:16px;overflow:hidden}
.result > div{padding:24px 28px}
.result > div + div{border-left:1px solid var(--line);background:var(--sub)}
.result h3{margin:0 0 6px;font-size:15px;font-weight:600;color:var(--meta)}
.result p{margin:0;color:var(--ink)}
details{margin-top:24px;border:1px solid var(--line);border-radius:12px}
summary{cursor:pointer;list-style:none;padding:16px 20px;font-size:16px;font-weight:600;color:var(--accent);display:flex;align-items:center;gap:10px}
summary::-webkit-details-marker{display:none}
summary svg{transition:transform .2s ease}
details[open] summary svg{transform:rotate(90deg)}
summary .hint{font-weight:400;color:var(--meta);font-size:14px}
details pre{margin:0;padding:20px;background:var(--grey);font:13px/1.6 var(--mono);white-space:pre;overflow-x:auto;border-radius:0 0 12px 12px;color:var(--strong)}
.ev{padding-bottom:16px}
.ev h4{margin:16px 20px 8px;font-size:14px;font-weight:600;color:var(--meta)}
.ev pre{border-radius:0}
.ev img{display:block;max-width:calc(100% - 40px);height:auto;margin:16px 20px;border:1px solid var(--line);border-radius:12px}
footer{padding:64px 0 80px;color:var(--meta);font-size:14px}
@media (max-width:900px){
 .wrap{padding:0 20px}
 .cover{grid-template-columns:1fr;min-height:0;padding-top:40px}
 .cover h1{font-size:40px}
 .route{display:none}
 .ba,.result{grid-template-columns:1fr}
 .result > div + div{border-left:0;border-top:1px solid var(--line)}
 .step.a{grid-template-columns:1fr;gap:24px}
 .step.a .txt{order:-1}
 .shot,.step figcaption,.ph{width:100%;max-width:380px}
}
@media (max-width:640px){
 .overview thead{display:none}
 .overview tr{display:grid;grid-template-columns:32px 1fr auto;column-gap:8px;padding:16px 0;border-bottom:1px solid var(--line)}
 .overview td{display:block;padding:0;border:0}
 .overview td:first-child,.overview td.t{width:auto}
 .overview td:nth-child(3){grid-column:2 / 4;grid-row:2;margin-top:6px}
 .overview td:nth-child(4){grid-column:3;grid-row:1}
}
.slide-wrap{overflow-x:auto;padding:8px 0 24px}
.slide{width:1072px;height:603px;margin:0 auto;background:var(--bg);border:1px solid var(--frame);border-radius:20px;
  padding:40px 48px 28px;display:grid;grid-template-rows:auto 1fr auto;gap:24px;box-shadow:0 2px 10px rgba(25,31,40,.06)}
.slide .top{display:flex;justify-content:space-between;align-items:flex-end;gap:24px}
.slide .top h2{margin:0;font-size:32px;line-height:1.3;letter-spacing:-0.02em;color:var(--ink);font-weight:700}
.slide .top .meta{margin:0 0 6px;font-size:15px;color:var(--meta);text-align:right;white-space:nowrap}
.slide .mid{display:grid;gap:20px;min-height:0;align-items:start}
.chg{display:grid;grid-template-rows:232px auto;border:1px solid var(--line);border-radius:16px;overflow:hidden;background:var(--sub)}
.chg .thumb{background:var(--grey) center top / cover no-repeat;border-bottom:1px solid var(--line)}
.chg .c{padding:16px 20px}
.chg h3{margin:0 0 6px;font-size:17px;line-height:1.45;color:var(--ink);font-weight:700;display:flex;gap:8px;align-items:flex-start;justify-content:space-between}
.chg p{margin:0;font-size:15px;line-height:1.6;color:var(--body)}
.side h3{margin:0 0 6px;font-size:14px;font-weight:600;color:var(--meta)}
.side p{margin:0 0 20px;font-size:15px;line-height:1.6;color:var(--body)}
.side p.now{color:var(--ink);font-weight:600}
.slide .foot{display:flex;justify-content:space-between;align-items:flex-end;font-size:13px;color:var(--meta);border-top:1px solid var(--line);padding-top:12px}
"""

CHEV = (
    '<svg width="14" height="14" viewBox="0 0 14 14" aria-hidden="true">'
    '<path d="M5 3l4 4-4 4" fill="none" stroke="currentColor" stroke-width="1.8" '
    'stroke-linecap="round" stroke-linejoin="round"/></svg>'
)


def kst_date_ko() -> str:
    now = datetime.now(timezone(timedelta(hours=9)))
    return f"{now.year}년 {now.month}월 {now.day}일"


def number_text(value: float) -> str:
    return format(value, "g")


def route_svg(items: list[dict]) -> str:
    if len(items) > 5:
        return ""
    pts = [(70, 60), (380, 250), (90, 440), (380, 630), (90, 820)][: len(items)]
    if not pts:
        return ""
    d = f"M{pts[0][0]} {pts[0][1]}" + "".join(
        f" C{pts[i - 1][0]} {pts[i - 1][1] + 130} {x} {y - 130} {x} {y}"
        for i, (x, y) in enumerate(pts)
        if i
    )
    height = pts[-1][1] + 80
    out = [
        f'<svg class="route" viewBox="0 0 460 {height}" role="img" aria-label="검증 순서">',
        f'<path class="path" d="{d}"/><path class="done" d="{d}"/>',
    ]
    for index, ((x, y), item) in enumerate(zip(pts, items)):
        out.append(
            f'<circle class="node" cx="{x}" cy="{y}" r="22"/>'
            f'<text class="num" x="{x}" y="{y}">{index + 1}</text>'
        )
        label_x = x + 36 if x < 230 else x - 36
        anchor = "start" if x < 230 else "end"
        out.append(
            f'<text class="lbl" x="{label_x}" y="{y + 44}" text-anchor="{anchor}">'
            f'{html.escape(str(item.get("title") or ""))}</text>'
        )
    out.append("</svg>")
    return "".join(out)


def format2_shell(title: str, body: str) -> str:
    return (
        '<!doctype html><html lang="ko" data-theme="light"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="color-scheme" content="light">'
        f'<title>{html.escape(title)}</title><style>{FORMAT2_CSS}</style></head>'
        f"<body>{body}</body></html>\n"
    )


def drop_route_lines(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.startswith("route="))


def visible_steps(run: Path, record: dict, include_local: bool) -> list[tuple[dict, Path]]:
    visible: list[tuple[dict, Path]] = []
    for step in step_entries(record):
        shot_value = step.get("screenshot")
        if not isinstance(shot_value, str) or not shot_value.strip():
            continue
        if step.get("local_only") and not include_local:
            continue
        path = resolve_run_path(run, shot_value)
        if path is not None and path.is_file():
            visible.append((step, path))
    return visible


def data_uri(data: bytes) -> str | None:
    mime = image_mime(data)
    if mime is None:
        return None
    return f"data:{mime};base64," + base64.b64encode(data).decode("ascii")


def step_entries(record: dict) -> list[dict]:
    entries: list[dict] = []
    for step in record.get("steps") or []:
        if isinstance(step, dict):
            entry = dict(step)
            entry.setdefault("marks", [])
            entries.append(entry)
        else:
            entries.append(
                {
                    "text": str(step),
                    "screenshot": None,
                    "sha256": None,
                    "caption": None,
                    "local_only": False,
                    "marks": [],
                }
            )
    return entries


CAPTURE_REMOVED = (
    '<div class="ph">이 캡처는 내부용 사본에만 있습니다. '
    "공유본에서는 고객 정보 보호를 위해 뺐습니다.</div>"
)
NO_CAPTURE = (
    '<div class="ph">이 단계는 화면 캡처가 없습니다. '
    "결과는 아래 증거 원문으로 확인할 수 있습니다.</div>"
)


ZOOM_HINT = (
    '<span class="zhint" aria-hidden="true"><svg width="14" height="14" viewBox="0 0 24 24" '
    'fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" '
    'stroke-linejoin="round"><path d="M15 3h6v6M9 21H3v-6M21 3l-7 7M3 21l7-7"/></svg>'
    '<span class="zin">크게 보기</span><span class="zout">클릭하면 닫힙니다</span></span>'
)


def render_figure(path: Path, caption: Any, marks: list) -> str:
    uri = data_uri(path.read_bytes())
    if uri is None:
        return ""
    caption_text = (
        mask_text(caption) if isinstance(caption, str) and caption.strip() else ""
    )
    pins: list[str] = []
    for mark in marks:
        if not isinstance(mark, dict):
            continue
        box = mark.get("box")
        if not isinstance(box, (list, tuple)) or len(box) != 4:
            continue
        try:
            x, y, w, h = (number_text(float(component)) for component in box)
        except (TypeError, ValueError):
            continue
        number = len(pins) + 1
        pins.append(
            f'<span class="box" style="left:{x}%;top:{y}%;width:{w}%;height:{h}%"></span>'
            f'<span class="pin" style="left:{x}%;top:{y}%">{number}</span>'
        )
    figcaption = (
        f"<figcaption>{html.escape(caption_text)}</figcaption>" if caption_text else ""
    )
    # Click-to-zoom without scripts: a hidden checkbox toggles the same frame into a
    # full-screen overlay, so the numbered boxes scale with the capture.
    zoom_id = "z" + hashlib.sha1(str(path).encode("utf-8")).hexdigest()[:10]
    return (
        f'<figure><input type="checkbox" class="zt" id="{zoom_id}">'
        f'<label class="zoom" for="{zoom_id}" title="클릭하면 크게 봅니다">'
        f'<span class="shot"><img alt="{html.escape(caption_text)}" src="{uri}">'
        f'{"".join(pins)}{ZOOM_HINT}</span></label>{figcaption}</figure>'
    )


def render_step(run: Path, step: dict, number: int, include_local: bool) -> str:
    text = html.escape(mask_text(str(step.get("text") or "")))
    label = f'<p class="slabel">{number}단계</p><p class="inst">{text}</p>'
    marks = step.get("marks") if isinstance(step.get("marks"), list) else []
    figure = ""
    notes = ""
    shot_value = step.get("screenshot")
    if isinstance(shot_value, str) and shot_value.strip():
        path = resolve_run_path(run, shot_value)
        if step.get("local_only") and not include_local:
            figure = CAPTURE_REMOVED
        elif path is not None and path.is_file():
            figure = render_figure(path, step.get("caption"), marks)
    if not figure:
        figure = NO_CAPTURE
    elif marks:
        items = []
        for position, mark in enumerate(
            [mark for mark in marks if isinstance(mark, dict)], 1
        ):
            note = html.escape(mask_text(str(mark.get("text") or "")))
            items.append(f'<li><span class="pin s">{position}</span>{note}</li>')
        if items:
            notes = '<ol class="notes">' + "".join(items) + "</ol>"
    return f'<div class="step a">{figure}<div class="txt">{label}{notes}</div></div>'


def render_scenario(
    run: Path, item: dict, index: int, chapter: int, include_local: bool
) -> str:
    cid = str(item.get("id"))
    record = read_record(run, cid) or {}
    judge = read_judge(run, cid) or {}
    verdict = judge.get("verdict")
    title = html.escape(str(item.get("title") or ""))
    steps = "".join(
        render_step(run, step, number, include_local)
        for number, step in enumerate(step_entries(record), 1)
    )
    expected = html.escape(mask_text(str(record.get("expected") or "기록 없음")))
    actual = html.escape(mask_text(str(record.get("actual") or "기록 없음")))
    result_class = "result failed" if verdict == "fail" else "result"
    return (
        '<section class="chapter">'
        f'<div class="sc-head"><h2><span class="no">{chapter}</span>'
        f"시나리오 {index}. {title}</h2>{verdict_chip(verdict)}</div>"
        f'<p class="lead">{html.escape(mask_text(str(item.get("when") or "")))}</p>'
        + steps
        + f'<div class="{result_class}"><div><h3>기대한 결과</h3><p>{expected}</p></div>'
        f'<div><h3>실제 결과</h3><p>{actual}</p></div></div>'
        + render_evidence_fold(run, record, judge, include_local)
        + "</section>"
    )


def evidence_block(path: Path, kind: Any) -> str:
    data = path.read_bytes()
    if image_mime(data) is not None:
        uri = data_uri(data)
        if uri:
            return f'<img alt="" src="{uri}">'
        return '<p class="muted">이미지 형식을 읽을 수 없음</p>'
    text = mask_text(drop_route_lines(data.decode("utf-8", errors="replace")))
    return f"<pre>{html.escape(text)}</pre>"


def render_evidence_fold(
    run: Path, record: dict, judge: dict, include_local: bool
) -> str:
    parts: list[str] = []
    attachments = [
        attachment
        for attachment in record.get("attachments") or []
        if isinstance(attachment, dict)
    ]
    if attachments:
        parts.append(
            '<ul class="att">'
            + "".join(
                f'<li><b>{html.escape(str(attachment.get("name") or ""))}</b></li>'
                for attachment in attachments
            )
            + "</ul>"
        )
    hints: list[str] = []
    kind = record.get("kind")
    artifact_path = resolve_run_path(run, record.get("artifact"))
    hidden = bool(record.get("local_only")) and not include_local
    if hidden:
        parts.append('<p class="muted">고객 정보 보호를 위해 뺐습니다</p>')
    elif artifact_path is not None and artifact_path.is_file():
        parts.append(evidence_block(artifact_path, kind))
        hints.append(evidence_label(kind))
    else:
        parts.append('<p class="muted">증거 파일 없음</p>')
    if hidden and attachments:
        parts.append(f'<p class="muted">첨부 {len(attachments)}개도 고객 정보 보호를 위해 뺐습니다</p>')
        attachments = []
    for attachment in attachments:
        parts.append(
            f'<h4>{html.escape(str(attachment.get("name") or ""))}</h4>'
        )
        path = resolve_run_path(run, attachment.get("path"))
        if path is not None and path.is_file():
            parts.append(evidence_block(path, None))
        else:
            parts.append('<p class="muted">첨부 파일 없음</p>')
    if attachments:
        hints.append(f"첨부 {len(attachments)}개")
    parts.append("<h4>판정 기록</h4>")
    output = judge.get("output")
    if isinstance(output, str) and output.strip():
        parts.append(f"<pre>{html.escape(mask_text(output.strip())[:1500])}</pre>")
        hints.append("판정 기록")
    else:
        parts.append('<p class="muted">판정 기록 없음</p>')
    hint = f'<span class="hint">{" · ".join(hints)}</span>' if hints else ""
    return (
        f"<details><summary>{CHEV}증거 원문 보기{hint}</summary>"
        '<div class="ev">' + "".join(parts) + "</div></details>"
    )


def result_line(total: int, passed: int) -> str:
    if passed == total:
        return f"시나리오 {total}개 모두 통과"
    return f"시나리오 {total}개 중 {passed}개 통과"


def environment_text(contract: dict) -> str | None:
    environment = contract.get("environment")
    if isinstance(environment, str) and environment.strip():
        return environment.strip()
    return None


def guardrail_rules(contract: dict) -> list[str]:
    return [
        mask_text(str(guardrail.get("rule")))
        for guardrail in contract.get("guardrails") or []
        if isinstance(guardrail, dict) and guardrail.get("rule")
    ]


def render_cover(contract: dict, items: list[dict], passed: int) -> str:
    total = len(items)
    date_line = kst_date_ko()
    environment = environment_text(contract)
    if environment:
        date_line += f" &nbsp;/&nbsp; {html.escape(environment)}"
    toc = "".join(
        f'<li><b>{index}</b>{html.escape(str(item.get("title") or ""))}</li>'
        for index, item in enumerate(items, 1)
    )
    route = route_svg(items)
    style = "" if route else ' style="grid-template-columns:minmax(0,1fr)"'
    return (
        f'<section class="cover"{style}><div>'
        f'<p class="meta">{date_line}</p>'
        f'<h1>{html.escape(str(contract.get("title") or ""))}'
        '<span class="sub">검증 매뉴얼</span></h1>'
        f'<ol class="toc">{toc}</ol>'
        f'<span class="tag">{html.escape(result_line(total, passed))}</span>'
        f"</div>{route}</section>"
    )


def render_work_chapter(contract: dict) -> str:
    story = contract.get("story") or {}
    before = html.escape(mask_text(str(story.get("before") or "")))
    after = html.escape(mask_text(str(story.get("after") or "")))
    rules = guardrail_rules(contract)
    keep = ""
    if rules:
        keep = '<div class="keep"><h3>이번에 바꾸지 않은 것</h3><ul>' + "".join(
            f"<li>{html.escape(rule)}</li>" for rule in rules
        ) + "</ul></div>"
    return (
        '<section class="chapter"><h2><span class="no">1</span>이번 업무</h2>'
        f'<div class="ba"><div><h3>이전에는</h3><p>{before}</p></div>'
        f'<div><h3>이번 변경 뒤</h3><p>{after}</p></div></div>'
        + keep
        + "</section>"
    )


def render_order_chapter(items: list[dict], verdicts: list[dict]) -> str:
    rows = "".join(
        "<tr>"
        f"<td>{index}</td>"
        f'<td class="t">{html.escape(str(item.get("title") or ""))}</td>'
        f"<td>{html.escape(mask_text(str(item.get('then') or '')))}</td>"
        f"<td>{verdict_chip(judge.get('verdict'))}</td>"
        "</tr>"
        for index, (item, judge) in enumerate(zip(items, verdicts), 1)
    )
    return (
        '<section class="chapter"><h2><span class="no">2</span>검증 순서</h2>'
        '<table class="overview"><thead><tr>'
        "<th>순서</th><th>시나리오</th><th>확인한 결과</th><th>결과</th>"
        f"</tr></thead><tbody>{rows}</tbody></table></section>"
    )


def looks_like_image(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            return image_mime(handle.read(16)) is not None
    except OSError:
        return False


def has_capture(run: Path, items: list[dict]) -> bool:
    for item in items:
        record = read_record(run, str(item.get("id"))) or {}
        for step in step_entries(record):
            path = resolve_run_path(run, step.get("screenshot"))
            if path is not None and path.is_file():
                return True
        path = resolve_run_path(run, record.get("artifact"))
        if path is not None and path.is_file() and looks_like_image(path):
            return True
        for attachment in record.get("attachments") or []:
            if not isinstance(attachment, dict):
                continue
            path = resolve_run_path(run, attachment.get("path"))
            if path is not None and path.is_file() and looks_like_image(path):
                return True
    return False


def representative_shot(run: Path, record: dict, include_local: bool) -> Path | None:
    visible = visible_steps(run, record, include_local)
    if visible:
        return visible[-1][1]
    if record.get("kind") == "screenshot" and not (
        record.get("local_only") and not include_local
    ):
        path = resolve_run_path(run, record.get("artifact"))
        if path is not None and path.is_file() and looks_like_image(path):
            return path
    return None


def render_slide(
    run: Path,
    contract: dict,
    meta: dict,
    items: list[dict],
    include_local: bool,
) -> str:
    title = html.escape(str(contract.get("title") or ""))
    cards: list[str] = []
    for item in items:
        record = read_record(run, str(item.get("id"))) or {}
        shot = representative_shot(run, record, include_local)
        if shot is None:
            continue
        uri = data_uri(shot.read_bytes())
        if uri is None:
            continue
        cards.append(
            f'<div class="chg"><div class="thumb" style="background-image:url({uri})"></div>'
            f'<div class="c"><h3>{html.escape(str(item.get("title") or ""))}</h3>'
            f'<p>{html.escape(mask_text(str(item.get("then") or "")))}</p></div></div>'
        )
    story = contract.get("story") if isinstance(contract.get("story"), dict) else {}
    before = html.escape(mask_text(str(story.get("before") or "")))
    after = html.escape(mask_text(str(story.get("after") or "")))
    side = ""
    if before:
        side += f"<h3>이전에는</h3><p>{before}</p>"
    if after:
        side += f'<h3>이제는</h3><p class="now">{after}</p>'
    date_line = f'<p class="meta">{kst_date_ko()} 배포</p>'
    columns = (
        f"repeat({len(cards)},minmax(0,1fr)) 300px"
        if cards
        else "minmax(0,1fr) 300px"
    )
    filler = "" if cards else "<div></div>"
    keys = [str(key) for key in meta.get("keys") or []]
    key_span = f'<span>{html.escape(", ".join(keys))}</span>' if keys else "<span></span>"
    return (
        '<div class="slide-wrap"><div class="slide">'
        f'<div class="top"><h2>{title}</h2>{date_line}</div>'
        f'<div class="mid" style="grid-template-columns:{columns}">{"".join(cards)}{filler}'
        f'<div class="side">{side}</div></div>'
        f'<div class="foot"><span></span>{key_span}</div></div></div>'
    )


def render_page_v2(
    run: Path, contract: dict, meta: dict, include_local: bool
) -> str:
    built = kst_date()
    items = [item for item in contract.get("acceptance") or [] if isinstance(item, dict)]
    verdicts = [read_judge(run, str(item.get("id"))) or {} for item in items]
    passed = sum(1 for judge in verdicts if judge.get("verdict") == "pass")
    total = len(items)
    scenarios = "".join(
        render_scenario(run, item, index, index + 2, include_local)
        for index, item in enumerate(items, 1)
    )
    slide_chapter = (
        f'<section class="chapter"><h2><span class="no">{total + 3}</span>'
        "배포 요약 장표</h2>"
        + render_slide(run, contract, meta, items, include_local)
        + "</section>"
    )
    if has_capture(run, items):
        footer = "<footer>이 문서의 화면은 테스트 사이트에서 직접 진행하며 캡처했습니다.</footer>"
    else:
        footer = f"<footer>이 매뉴얼은 {built} 에 만들었습니다.</footer>"
    body = (
        '<div class="wrap">'
        + render_cover(contract, items, passed)
        + render_work_chapter(contract)
        + render_order_chapter(items, verdicts)
        + scenarios
        + slide_chapter
        + footer
        + "</div>"
    )
    title = str(contract.get("title") or "")
    return format2_shell(f"{title} 검증 매뉴얼", body)


def render_manual(run: Path, contract: dict, meta: dict, include_local: bool) -> str:
    if run_format(run) == 2:
        return render_page_v2(run, contract, meta, include_local)
    return render_page(run, contract, include_local)


def cmd_build(args: argparse.Namespace) -> int:
    run = Path(args.run).expanduser().resolve()
    contract = load_contract(run)
    meta = load_meta(run)
    full = run / "manual.html"
    shared = run / "manual-shared.html"
    full.write_text(render_manual(run, contract, meta, include_local=True), encoding="utf-8")
    shared.write_text(render_manual(run, contract, meta, include_local=False), encoding="utf-8")
    print(f"매뉴얼: {full}")
    print(f"공유본: {shared}")
    return 0


# ---------------- publish ----------------


def run_external(argv: list[str]) -> str:
    completed = subprocess.run(argv, capture_output=True, text=True)
    if completed.returncode != 0:
        detail = (completed.stdout + completed.stderr).strip()
        raise ManualError(f"external command failed ({completed.returncode}): {' '.join(argv)}\n{detail}")
    return completed.stdout


def extract_url(text: str) -> str | None:
    matches = URL_RE.findall(text or "")
    if not matches:
        return None
    return matches[-1].rstrip(".,;:)")


def slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug[:40].strip("-") or "manual"


def publish_slug(run: Path, meta: dict) -> str:
    dir_name = run.name
    if dir_name == "verify-manual" and run.parent.name:
        dir_name = run.parent.name
    dir_slug = slugify(dir_name)
    keys = meta.get("keys") or meta.get("issue_keys") or []
    if keys:
        return f"{str(keys[0]).strip().lower()}-{dir_slug}"
    return dir_slug


def publish_targets(meta: dict) -> tuple[list[str], dict | None]:
    keys = meta.get("keys") or meta.get("issue_keys") or []
    slack = meta.get("slack")
    return [str(key) for key in keys], slack if isinstance(slack, dict) else None


def published_state(meta: dict) -> dict:
    value = meta.get("published")
    if not isinstance(value, dict):
        value = {}
        meta["published"] = value
    return value


def mark_published(run: Path, meta: dict, target: str, **extra: Any) -> None:
    published_state(meta)[target] = {"at": utcnow(), **extra}
    write_json(run / "meta.json", meta)


def already_published(published: dict, target: str, shared_sha: str, force: bool) -> bool:
    """Skip a target only when the page it received is the page built now."""
    if force:
        return False
    entry = published.get(target)
    return isinstance(entry, dict) and entry.get("sha256") == shared_sha


def cmd_publish(args: argparse.Namespace) -> int:
    run = Path(args.run).expanduser().resolve()
    result = evaluate_run(run)
    if result.reasons:
        problems = exception_problems(run, result.exception) if result.exception else []
        if not result.exception or problems:
            for reason in result.reasons:
                print(f"BLOCK: {reason}")
            for problem in problems:
                print(f"BLOCK: 예외 승인 기록이 유효하지 않다: {problem}")
            raise ManualError("check 실패로 publish 를 거부한다")
    contract = load_contract(run)
    meta = load_meta(run)
    force = bool(getattr(args, "force", False))
    full = run / "manual.html"
    shared = run / "manual-shared.html"
    full.write_text(render_manual(run, contract, meta, include_local=True), encoding="utf-8")
    shared.write_text(render_manual(run, contract, meta, include_local=False), encoding="utf-8")
    published = published_state(meta)
    shared_sha = hashlib.sha256(shared.read_bytes()).hexdigest()
    name = f"vm-{publish_slug(run, meta)}"
    imshare = published.get("imshare")
    link = imshare.get("link") if isinstance(imshare, dict) else None
    if not args.no_imshare and not already_published(published, "imshare", shared_sha, force):
        output = run_external(
            [str(DEFAULT_IM), "share", "push", str(shared), "--name", name]
        )
        link = extract_url(output)
        mark_published(run, meta, "imshare", sha256=shared_sha, link=link, name=name)
    keys, slack = publish_targets(meta)
    body = f"완료 검증 매뉴얼: {link}" if link else "완료 검증 매뉴얼을 첨부했습니다."
    for key in keys:
        attach_target = f"jira:{key}:attach"
        comment_target = f"jira:{key}:comment"
        if not already_published(published, attach_target, shared_sha, force):
            run_external([sys.executable, str(DEFAULT_JIRA), "attach", key, str(shared)])
            mark_published(run, meta, attach_target, sha256=shared_sha)
        if not already_published(published, comment_target, shared_sha, force):
            run_external([sys.executable, str(DEFAULT_JIRA), "comment", key, "--body", body])
            mark_published(run, meta, comment_target, sha256=shared_sha)
    if slack and slack.get("via") == "caller" and slack.get("thread_ts"):
        thread_ts = str(slack["thread_ts"])
        if not already_published(published, "slack:upload", shared_sha, force):
            run_external(
                [
                    sys.executable,
                    str(DEFAULT_SLACK),
                    "upload",
                    "--thread-ts",
                    thread_ts,
                    "--file",
                    str(shared),
                ]
            )
            mark_published(run, meta, "slack:upload", sha256=shared_sha)
        if not already_published(published, "slack:reply", shared_sha, force):
            run_external(
                [
                    sys.executable,
                    str(DEFAULT_SLACK),
                    "reply",
                    "--thread-ts",
                    thread_ts,
                    "--bullet",
                    body,
                ]
            )
            mark_published(run, meta, "slack:reply", sha256=shared_sha)
    print(f"로컬 파일: {full}")
    print(f"공유 파일: {shared}")
    if link:
        print(f"링크: {link}")
    for key in keys:
        print(f"지라 첨부: {key}")
    if slack and slack.get("thread_ts"):
        print(f"슬랙 스레드: {slack['thread_ts']}")
    return 0


# ---------------- CLI ----------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="manual.py",
        description="완료 검증 세 기준 계약, 증거, 판정, 매뉴얼",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", help="계약을 검증하고 실행 디렉터리를 만든다")
    init.add_argument("--run", required=True)
    init.add_argument("--contract", required=True)
    init.add_argument("--issue-key", action="append", default=[])
    init.add_argument("--gate-key", action="append", default=[])
    init.add_argument("--slack", help="via=caller,thread_ts=TS")
    init.add_argument("--owner", help="이 실행을 소유한 프로그램/런/이슈 키")
    init.add_argument("--format", choices=("1", "2"), default="2", help="계약 형식")
    init.set_defaults(func=cmd_init)

    card = sub.add_parser("card", help="세 기준을 사람이 읽는 형태로 출력한다")
    card.add_argument("--run", required=True)
    card.add_argument("--format", choices=("markdown", "html"), default="markdown")
    card.set_defaults(func=cmd_card)

    add = sub.add_parser("add", help="증거를 복사하고 기록한다")
    add.add_argument("--run", required=True)
    add.add_argument("--criterion", required=True)
    add.add_argument("--kind", required=True, choices=EVIDENCE_KINDS)
    add.add_argument("--artifact", required=True)
    add.add_argument("--step", action="append", help="단계 설명, 여러 번 쓸 수 있다")
    add.add_argument("--steps-file", help='[{"text","screenshot","caption","local_only"}] JSON 배열')
    add.add_argument("--attach", action="append", help="추가 증거 파일, 여러 번 쓸 수 있다")
    add.add_argument("--expected", required=True)
    add.add_argument("--actual", required=True)
    add.add_argument("--collector", required=True)
    add.add_argument("--local-only", action="store_true")
    add.set_defaults(func=cmd_add)

    judge = sub.add_parser("judge", help="판정 출력을 저장한다")
    judge.add_argument("--run", required=True)
    judge.add_argument("--criterion", required=True)
    judge.add_argument("--judge-output", required=True)
    judge.set_defaults(func=cmd_judge)

    check = sub.add_parser("check", help="모든 기준이 통과했는지 본다")
    check.add_argument("--run", required=True)
    check.set_defaults(func=cmd_check)

    exception = sub.add_parser("exception", help="승인 페이지의 예외 승인을 기록한다")
    exception.add_argument("--run", required=True)
    exception.add_argument("--approval-result", required=True)
    exception.set_defaults(func=cmd_exception)

    build = sub.add_parser("build", help="매뉴얼 페이지를 만든다")
    build.add_argument("--run", required=True)
    build.set_defaults(func=cmd_build)

    publish = sub.add_parser("publish", help="매뉴얼을 공유하고 티켓과 슬랙에 알린다")
    publish.add_argument("--run", required=True)
    publish.add_argument("--no-imshare", action="store_true")
    publish.add_argument("--force", action="store_true")
    publish.set_defaults(func=cmd_publish)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except (ManualError, OSError) as exc:
        print(f"verify-manual: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
