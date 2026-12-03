"""Offline validator and pytest suite for Scion GitHub trigger & schedule specs.

Validates YAML syntax, Scion v0.4.0-preview.5 schema invariants, prompt
interpolation safety (`triggertemplate` rules), and secret/hygiene guards for
all declarative configs under `integrations/scion/triggers/`.

Run either via pytest or directly:
    uv run --frozen pytest integrations/scion/triggers/validate_triggers.py
    uv run --frozen python integrations/scion/triggers/validate_triggers.py
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any

import yaml

TRIGGERS_DIR = Path(__file__).resolve().parent

# Scion v0.4.0-preview.5 limits (pkg/triggertemplate/slots.go & docs/triggers.md)
MAX_RULES_PER_TRIGGER = 8
MAX_RULE_BYTES = 4096
MAX_ACTIONS_PER_TRIGGER = 8
MAX_TASK_BYTES = 16384
MAX_NAME_BYTES = 63
MAX_BRANCH_BYTES = 100
MAX_CONCURRENT_DISPATCHES = 50
MAX_FIRES_PER_MINUTE = 600

VALID_SOURCE_KINDS = {"github", "webhook"}
VALID_SUBJECT_MODES = {"new", "skip", "reuse"}
VALID_RULE_DIALECTS = {"cel", "system_one"}
VALID_ACTION_TYPES = {"dispatch_agent", "message", "github.comment", "exec"}
VALID_GITHUB_TOKEN_MODES = {"installation", "user_preferred"}
VALID_NOTIFY_OUTCOMES = {"failed", "refused", "expired", "skipped"}
VALID_SCHEDULE_EVENT_TYPES = {"dispatch_agent", "message", "exec"}

# Reserved agent label keys refused at authoring by Scion Hub
RESERVED_AGENT_LABELS = {
    "trigger",
    "trigger_event",
    "trigger_source",
    "scion.dev/github-token-source-project",
}

# Trusted placeholder prefixes (pkg/triggertemplate/classify.go)
TRUSTED_PREFIXES = (
    "event.id",
    "event.source.kind",
    "event.source.id",
    "event.source.name",
    "event.received_at",
    "trigger.id",
    "trigger.name",
    "project.id",
    "project.name",
)
POST_FIRE_PREFIXES = (
    "result.agent_id",
    "result.agent_name",
    "result.agent_url",
    "result.fire_id",
)
UNTRUSTED_EXACT = {"event.type", "event.subject", "event.occurred_at"}
UNTRUSTED_PREFIXES = ("event.attributes.", "event.payload.")

PLACEHOLDER_RE = re.compile(r"(?<!\$)\$\{([A-Za-z0-9_.\[\]]+)(\?)?\}")
CRON_FIELD_RE = re.compile(r"^[0-9*,/\-]+$")

# Patterns that must never appear in public trigger configs
FORBIDDEN_SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("GitHub classic PAT", re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{16,}\b")),
    ("GitHub fine-grained PAT", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{16,}\b")),
    ("Scion UAT", re.compile(r"\bscion_pat_[A-Za-z0-9_]{8,}\b")),
    ("Private key PEM block", re.compile(r"-{5}BEGIN [A-Z ]*PRIVATE KEY-{5}")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b")),
    ("Hardcoded Bearer token", re.compile(r"Bearer\s+[A-Za-z0-9._-]{24,}")),
    ("Real Esmeralda GCP project ID", re.compile(r"\besm-(?:dev|stg|prd)-[a-z0-9-]+\b")),
]


def _load_yaml_files() -> dict[str, tuple[str, dict[str, Any]]]:
    files: dict[str, tuple[str, dict[str, Any]]] = {}
    for path in sorted(TRIGGERS_DIR.glob("*.yaml")):
        raw = path.read_text(encoding="utf-8")
        data = yaml.safe_load(raw)
        assert isinstance(data, dict), f"{path.name}: top-level YAML document must be a mapping"
        files[path.name] = (raw, data)
    return files


def _is_schedule(doc: dict[str, Any]) -> bool:
    return "cronExpr" in doc


def _extract_placeholders(text: str) -> list[tuple[str, bool]]:
    """Return list of (path, is_optional) tuples for `${path}` / `${path?}` placeholders."""
    return [(m.group(1), bool(m.group(2))) for m in PLACEHOLDER_RE.finditer(text)]


def _classify_placeholder(path: str) -> str:
    if path in TRUSTED_PREFIXES:
        return "trusted"
    if path in POST_FIRE_PREFIXES:
        return "post_fire"
    if path in UNTRUSTED_EXACT or path.startswith(UNTRUSTED_PREFIXES):
        return "untrusted"
    return "unknown"


def _is_covered_by_untrusted_vars(path: str, allowlist: list[str]) -> bool:
    for entry in allowlist:
        if entry == path:
            return True
        if entry.endswith(".*") and path.startswith(entry[:-1]):
            return True
    return False


def validate_trigger_doc(filename: str, doc: dict[str, Any]) -> list[str]:
    errors: list[str] = []

    name = doc.get("name")
    if not isinstance(name, str) or not name.strip():
        errors.append(f"{filename}: missing non-empty string 'name'")

    source = doc.get("source")
    if not isinstance(source, dict) or source.get("kind") not in VALID_SOURCE_KINDS:
        errors.append(f"{filename}: 'source.kind' must be one of {sorted(VALID_SOURCE_KINDS)}")

    match = doc.get("match")
    if not isinstance(match, dict):
        errors.append(f"{filename}: missing 'match' mapping")
    else:
        types = match.get("types")
        if not isinstance(types, list) or not types or not all(isinstance(t, str) and t for t in types):
            errors.append(f"{filename}: 'match.types' must be a non-empty list of strings")
        rules = match.get("rules")
        if not isinstance(rules, list) or not (1 <= len(rules) <= MAX_RULES_PER_TRIGGER):
            errors.append(f"{filename}: 'match.rules' must contain 1..{MAX_RULES_PER_TRIGGER} elements")
        else:
            for idx, rule in enumerate(rules):
                if not isinstance(rule, dict):
                    errors.append(f"{filename}: match.rules[{idx}] must be a mapping")
                    continue
                if rule.get("dialect") not in VALID_RULE_DIALECTS:
                    errors.append(f"{filename}: match.rules[{idx}].dialect invalid: {rule.get('dialect')!r}")
                expr = rule.get("expr")
                if not isinstance(expr, str) or not expr.strip():
                    errors.append(f"{filename}: match.rules[{idx}].expr must be a non-empty string")
                elif len(expr.encode("utf-8")) > MAX_RULE_BYTES:
                    errors.append(f"{filename}: match.rules[{idx}].expr exceeds {MAX_RULE_BYTES} bytes")

    subject = doc.get("subject")
    if not isinstance(subject, dict) or subject.get("mode") not in VALID_SUBJECT_MODES:
        errors.append(f"{filename}: 'subject.mode' must be one of {sorted(VALID_SUBJECT_MODES)}")
    elif subject.get("mode") == "skip" and subject.get("coalesce_window"):
        errors.append(f"{filename}: 'subject.coalesce_window' should only be set with mode 'reuse'")

    actions = doc.get("actions")
    if not isinstance(actions, list) or not (1 <= len(actions) <= MAX_ACTIONS_PER_TRIGGER):
        errors.append(f"{filename}: 'actions' must contain 1..{MAX_ACTIONS_PER_TRIGGER} elements")
    else:
        for idx, action in enumerate(actions):
            if not isinstance(action, dict):
                errors.append(f"{filename}: actions[{idx}] must be a mapping")
                continue
            action_type = action.get("type")
            if action_type not in VALID_ACTION_TYPES:
                errors.append(f"{filename}: actions[{idx}].type invalid: {action_type!r}")
                continue
            if action_type == "dispatch_agent":
                errors.extend(_validate_dispatch_agent_action(filename, idx, action, source))

    max_pm = doc.get("maxFiresPerMinute", 0)
    if not isinstance(max_pm, int) or not (0 <= max_pm <= MAX_FIRES_PER_MINUTE):
        errors.append(f"{filename}: maxFiresPerMinute must be 0..{MAX_FIRES_PER_MINUTE}")

    max_conc = doc.get("maxConcurrentDispatches", 1)
    if not isinstance(max_conc, int) or not (1 <= max_conc <= MAX_CONCURRENT_DISPATCHES):
        errors.append(f"{filename}: maxConcurrentDispatches must be 1..{MAX_CONCURRENT_DISPATCHES}")

    notify = doc.get("notify")
    if isinstance(notify, dict):
        outcomes = notify.get("onOutcomes", [])
        if not isinstance(outcomes, list) or any(o not in VALID_NOTIFY_OUTCOMES for o in outcomes):
            errors.append(f"{filename}: notify.onOutcomes contains invalid outcome(s): {outcomes!r}")

    return errors


def _validate_dispatch_agent_action(
    filename: str,
    idx: int,
    action: dict[str, Any],
    source: Any,
) -> list[str]:
    errors: list[str] = []
    prefix = f"{filename}: actions[{idx}]"

    template = action.get("template")
    if not isinstance(template, str) or not template.strip():
        errors.append(f"{prefix}.template must be a non-empty string")
    elif "${" in template:
        errors.append(f"{prefix}.template must be a literal name (Scion forbids templating 'template')")

    if action.get("ephemeral") is not False:
        errors.append(f"{prefix}.ephemeral must be false (Scion v0.4.0-preview.5 refuses ephemeral=true)")

    gh_token = action.get("githubToken")
    if gh_token not in VALID_GITHUB_TOKEN_MODES:
        errors.append(f"{prefix}.githubToken must be one of {sorted(VALID_GITHUB_TOKEN_MODES)}")
    elif isinstance(source, dict) and source.get("kind") == "github" and gh_token != "installation":
        errors.append(f"{prefix}.githubToken must be 'installation' for GitHub App triggers")

    task = action.get("task")
    if not isinstance(task, str) or not task.strip():
        errors.append(f"{prefix}.task must be a non-empty string")
    elif len(task.encode("utf-8")) > MAX_TASK_BYTES:
        errors.append(f"{prefix}.task exceeds {MAX_TASK_BYTES} bytes")

    labels = action.get("labels") or {}
    if not isinstance(labels, dict):
        errors.append(f"{prefix}.labels must be a mapping")
    else:
        for k in labels:
            if k in RESERVED_AGENT_LABELS:
                errors.append(f"{prefix}.labels uses reserved Scion label key {k!r}")

    untrusted_vars = action.get("untrustedVars")
    if not isinstance(untrusted_vars, list) or not all(isinstance(v, str) and v for v in untrusted_vars):
        errors.append(f"{prefix}.untrustedVars must be an explicit list of untrusted placeholder paths")
        untrusted_vars = []

    pre_fire_slots: dict[str, str] = {}
    for slot_key in ("task", "agentName", "branch", "reuseMessage"):
        val = action.get(slot_key)
        if isinstance(val, str):
            pre_fire_slots[slot_key] = val
    if isinstance(labels, dict):
        for k, v in labels.items():
            if isinstance(v, str):
                pre_fire_slots[f"labels.{k}"] = v

    post_fire_slots: dict[str, str] = {}
    ack = action.get("ackComment")
    if isinstance(ack, dict) and isinstance(ack.get("body"), str):
        post_fire_slots["ackComment.body"] = ack["body"]

    used_untrusted: set[str] = set()
    for slot_name, slot_text in pre_fire_slots.items():
        for path, _opt in _extract_placeholders(slot_text):
            cls = _classify_placeholder(path)
            if cls == "post_fire":
                errors.append(f"{prefix}.{slot_name}: post-fire placeholder ${{{path}}} not allowed in pre-fire slot")
            elif cls == "unknown":
                errors.append(f"{prefix}.{slot_name}: unrecognized placeholder path ${{{path}}}")
            elif cls == "untrusted":
                used_untrusted.add(path)
                if not _is_covered_by_untrusted_vars(path, untrusted_vars):
                    errors.append(f"{prefix}.{slot_name}: untrusted placeholder ${{{path}}} missing from untrustedVars")

    for slot_name, slot_text in post_fire_slots.items():
        for path, _opt in _extract_placeholders(slot_text):
            cls = _classify_placeholder(path)
            if cls == "unknown":
                errors.append(f"{prefix}.{slot_name}: unrecognized placeholder path ${{{path}}}")
            elif cls == "untrusted":
                used_untrusted.add(path)
                if not _is_covered_by_untrusted_vars(path, untrusted_vars):
                    errors.append(f"{prefix}.{slot_name}: untrusted placeholder ${{{path}}} missing from untrustedVars")

    for allowed in untrusted_vars:
        if allowed.endswith(".*"):
            prefix_match = allowed[:-1]
            if not any(u.startswith(prefix_match) for u in used_untrusted):
                errors.append(f"{prefix}.untrustedVars contains unused wildcard {allowed!r}")
        elif allowed not in used_untrusted:
            errors.append(f"{prefix}.untrustedVars contains unused entry {allowed!r}")

    task = action.get("task")
    if isinstance(task, str):
        errors.extend(_check_task_shell_metachars(f"{prefix}.task", task, allow_scion_placeholders=True))

    return errors


def _check_task_shell_metachars(label: str, task: str, *, allow_scion_placeholders: bool) -> list[str]:
    """Defense in depth: disallow shell expansion tokens in static task template text."""
    errs: list[str] = []
    if "`" in task:
        errs.append(f"{label}: task template must not contain backticks (`); use plain prose or single quotes")
    if "$(" in task:
        errs.append(f"{label}: task template must not contain '$(' command substitution syntax")
    residual = PLACEHOLDER_RE.sub("", task) if allow_scion_placeholders else task
    if "${" in residual:
        errs.append(f"{label}: task template must not contain shell '${{' expansion syntax")
    return errs


def validate_schedule_doc(filename: str, doc: dict[str, Any]) -> list[str]:
    errors: list[str] = []

    name = doc.get("name")
    if not isinstance(name, str) or not name.strip():
        errors.append(f"{filename}: missing non-empty string 'name'")

    cron = doc.get("cronExpr")
    if not isinstance(cron, str) or not cron.strip():
        errors.append(f"{filename}: missing non-empty string 'cronExpr'")
    else:
        if cron.startswith(("CRON_TZ=", "TZ=")):
            errors.append(f"{filename}: cronExpr must not carry CRON_TZ=/TZ= prefix; use timeZone instead")
        fields = cron.split()
        if len(fields) != 5 or not all(CRON_FIELD_RE.match(f) for f in fields):
            errors.append(f"{filename}: cronExpr must be a valid 5-field cron expression: {cron!r}")

    tz = doc.get("timeZone")
    if tz is not None and (not isinstance(tz, str) or tz != tz.strip() or tz == "Local"):
        errors.append(f"{filename}: invalid timeZone {tz!r}")

    event_type = doc.get("eventType")
    if event_type not in VALID_SCHEDULE_EVENT_TYPES:
        errors.append(f"{filename}: eventType must be one of {sorted(VALID_SCHEDULE_EVENT_TYPES)}")

    if event_type == "dispatch_agent":
        template = doc.get("template")
        if not isinstance(template, str) or not template.strip() or "${" in template:
            errors.append(f"{filename}: template must be a literal non-empty string")
        task = doc.get("task")
        if not isinstance(task, str) or not task.strip():
            errors.append(f"{filename}: task must be a non-empty string")
        elif len(task.encode("utf-8")) > MAX_TASK_BYTES:
            errors.append(f"{filename}: task exceeds {MAX_TASK_BYTES} bytes")
        else:
            errors.extend(_check_task_shell_metachars(f"{filename}.task", task, allow_scion_placeholders=False))

    return errors


def scan_for_secrets(filename: str, raw: str) -> list[str]:
    errors: list[str] = []
    for label, pattern in FORBIDDEN_SECRET_PATTERNS:
        if pattern.search(raw):
            errors.append(f"{filename}: forbidden {label} pattern detected")
    return errors


def validate_all() -> list[str]:
    errors: list[str] = []
    yaml_files = _load_yaml_files()
    expected = {
        "issue-labeled-builder.yaml",
        "pr-opened-reviewer.yaml",
        "weekly-docs-auditor.yaml",
    }
    missing = expected - set(yaml_files)
    if missing:
        errors.append(f"Missing expected trigger/schedule YAML files: {sorted(missing)}")

    for filename, (raw, doc) in yaml_files.items():
        errors.extend(scan_for_secrets(filename, raw))
        if _is_schedule(doc):
            errors.extend(validate_schedule_doc(filename, doc))
        else:
            errors.extend(validate_trigger_doc(filename, doc))

    # Semantic guardrails specific to Esmeralda's trigger workflows
    if "issue-labeled-builder.yaml" in yaml_files:
        _, builder = yaml_files["issue-labeled-builder.yaml"]
        task = builder["actions"][0]["task"]
        if "${event.attributes.title}" not in task:
            errors.append("issue-labeled-builder.yaml: task must inject ${event.attributes.title}")
        if "${event.payload.issue.body?}" not in task:
            errors.append(
                "issue-labeled-builder.yaml: task must inject ${event.payload.issue.body?} "
                "(event.attributes.body is omitted by Scion on github.issues.labeled)"
            )
        if "${event.attributes.body" in task:
            errors.append(
                "issue-labeled-builder.yaml: do not use event.attributes.body on github.issues.labeled"
            )
        if builder.get("subject", {}).get("mode") != "skip":
            errors.append("issue-labeled-builder.yaml: subject.mode must be 'skip' to dedupe by issue number")

    if "pr-opened-reviewer.yaml" in yaml_files:
        _, reviewer = yaml_files["pr-opened-reviewer.yaml"]
        task = reviewer["actions"][0]["task"]
        for required_placeholder in (
            "${event.attributes.number}",
            "${event.attributes.title}",
            "${event.attributes.base_ref}",
            "${event.attributes.head_ref}",
        ):
            if required_placeholder not in task:
                errors.append(f"pr-opened-reviewer.yaml: task must inject {required_placeholder}")
        if "NEVER approve" not in task or "NEVER merge" not in task:
            errors.append("pr-opened-reviewer.yaml: task must explicitly forbid auto-approving and merging")
        if reviewer.get("subject", {}).get("mode") != "skip":
            errors.append("pr-opened-reviewer.yaml: subject.mode must be 'skip' to dedupe by PR number")

    readme = TRIGGERS_DIR / "README.md"
    if not readme.exists():
        errors.append("README.md is missing")
    else:
        errors.extend(scan_for_secrets("README.md", readme.read_text(encoding="utf-8")))

    return errors


# --- pytest entrypoints ---


def test_all_scion_triggers_valid() -> None:
    errors = validate_all()
    assert not errors, "Trigger validation failed:\n" + "\n".join(f"- {e}" for e in errors)


def test_rejects_uncovered_untrusted_placeholder() -> None:
    sample = {
        "name": "bad-trigger",
        "source": {"kind": "github", "id": ""},
        "match": {
            "types": ["github.issues.labeled"],
            "rules": [{"dialect": "cel", "expr": "event.attributes.label == 'ready'"}],
        },
        "subject": {"mode": "skip"},
        "actions": [
            {
                "type": "dispatch_agent",
                "template": "esmeralda-builder",
                "ephemeral": False,
                "githubToken": "installation",
                "task": "Work on ${event.attributes.title}",
                "untrustedVars": [],
            }
        ],
    }
    errs = validate_trigger_doc("sample.yaml", sample)
    assert any("missing from untrustedVars" in e for e in errs)


def test_rejects_post_fire_placeholder_in_task() -> None:
    sample = {
        "name": "bad-post-fire",
        "source": {"kind": "github", "id": ""},
        "match": {
            "types": ["github.issues.labeled"],
            "rules": [{"dialect": "cel", "expr": "event.attributes.label == 'ready'"}],
        },
        "subject": {"mode": "skip"},
        "actions": [
            {
                "type": "dispatch_agent",
                "template": "esmeralda-builder",
                "ephemeral": False,
                "githubToken": "installation",
                "task": "Agent ${result.agent_name}",
                "untrustedVars": [],
            }
        ],
    }
    errs = validate_trigger_doc("sample.yaml", sample)
    assert any("not allowed in pre-fire slot" in e for e in errs)


def test_rejects_reserved_label_key() -> None:
    sample = {
        "name": "bad-label",
        "source": {"kind": "github", "id": ""},
        "match": {
            "types": ["github.issues.labeled"],
            "rules": [{"dialect": "cel", "expr": "event.attributes.label == 'ready'"}],
        },
        "subject": {"mode": "skip"},
        "actions": [
            {
                "type": "dispatch_agent",
                "template": "esmeralda-builder",
                "ephemeral": False,
                "githubToken": "installation",
                "labels": {"trigger": "custom"},
                "task": "Static task",
                "untrustedVars": [],
            }
        ],
    }
    errs = validate_trigger_doc("sample.yaml", sample)
    assert any("reserved Scion label key" in e for e in errs)


def test_rejects_secret_patterns() -> None:
    fake_pat = "ghp_" + "A" * 36
    errs = scan_for_secrets("leak.yaml", f"token: {fake_pat}\n")
    assert any("GitHub classic PAT" in e for e in errs)


def test_rejects_shell_metachars_in_trigger_and_schedule_tasks() -> None:
    for bad_task, needle in (
        ("Run `make test`", "backticks"),
        ("Run $(id)", "command substitution"),
        ("Read ${HOME}", "expansion syntax"),
    ):
        trigger = {
            "name": "bad-shell",
            "source": {"kind": "github", "id": ""},
            "match": {
                "types": ["github.issues.labeled"],
                "rules": [{"dialect": "cel", "expr": "event.attributes.label == 'ready'"}],
            },
            "subject": {"mode": "skip"},
            "actions": [
                {
                    "type": "dispatch_agent",
                    "template": "esmeralda-builder",
                    "ephemeral": False,
                    "githubToken": "installation",
                    "task": bad_task,
                    "untrustedVars": [],
                }
            ],
        }
        # Note: PLACEHOLDER_RE strips valid `${HOME}` syntax only to check unknown paths above;
        # raw shell syntax like `${HOME:-x}` or backticks/`$(` are always caught.
        sched = {
            "name": "bad-sched",
            "cronExpr": "0 9 * * 1",
            "timeZone": "UTC",
            "eventType": "dispatch_agent",
            "template": "esmeralda-reviewer",
            "task": bad_task,
        }
        assert any(needle in e for e in validate_schedule_doc("sched.yaml", sched)), bad_task
        if "${" not in bad_task:
            assert any(needle in e for e in validate_trigger_doc("trig.yaml", trigger)), bad_task
    brace_trigger = {
        "name": "bad-brace",
        "source": {"kind": "github", "id": ""},
        "match": {
            "types": ["github.issues.labeled"],
            "rules": [{"dialect": "cel", "expr": "event.attributes.label == 'ready'"}],
        },
        "subject": {"mode": "skip"},
        "actions": [
            {
                "type": "dispatch_agent",
                "template": "esmeralda-builder",
                "ephemeral": False,
                "githubToken": "installation",
                "task": "Use ${HOME:-/tmp}",
                "untrustedVars": [],
            }
        ],
    }
    assert any("expansion syntax" in e for e in validate_trigger_doc("trig.yaml", brace_trigger))


if __name__ == "__main__":
    validation_errors = validate_all()
    if validation_errors:
        print("Scion trigger validation failed:", file=sys.stderr)
        for err in validation_errors:
            print(f"  - {err}", file=sys.stderr)
        sys.exit(1)
    print("All Scion trigger and schedule specifications are valid.")
