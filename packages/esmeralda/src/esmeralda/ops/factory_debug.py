# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""``esmeralda factory logs | look | conversations | inspect``: debug factory agents without the Scion CLI.

``logs``, ``look`` and ``conversations`` go through the hub API, over the same ``--auth`` paths as
``factory status`` (``ops/factory.py``):

* ``logs``: ``agent.log`` relayed hub -> broker (``GET .../agents/{agent}/logs``, what ``scion logs`` reads);
* ``look``: the agent's terminal (``tmux capture-pane`` through ``POST .../exec``, what ``scion look`` runs),
  or the screen saved at its last suspend; a stopped agent has no terminal;
* ``conversations``: the project's conversations and messages, the caller's hub notifications, and each
  agent's initial task and creator. Agents delegate through the task given at start, not through chat,
  so an empty chat is normal.

``inspect`` is an operator post-mortem for a stopped agent. Over IAP SSH to the hub VM it copies, read
only, the container's gemini-cli session history and the git state of its workspace (``docker cp`` and
``docker logs`` only: it never starts a container or runs anything inside one), to a local directory
outside the repository, and prints a summary of model calls, tool calls, the last actions and any
pending confirmation. Credentials in the container (the Scion token, harness secrets) are never copied.
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import shlex
import subprocess
import tarfile
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

from esmeralda.ops import factory
from esmeralda.ops.repo import OpsError
from esmeralda.ops.scion_hub import HubClient, HubError

INSPECT_CACHE = Path("~/.cache/esmeralda/factory-inspect")
AGENT_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
ALLOWED_KEYS: tuple[str, ...] = ("Enter", "Escape", "Up", "Down", "1", "2", "3")
DONE_STATUSES = {"success", "error", "cancelled"}
CONFIRM_STATUSES = {"awaiting_approval"}
BEGIN, END = "ESMERALDA-INSPECT-BEGIN", "ESMERALDA-INSPECT-END"
TASK_PREVIEW = 400

# ------------------------------------------------------------------------------------------
# hub lookups
# ------------------------------------------------------------------------------------------


def _check_agent_name(agent: str) -> str:
    if not AGENT_RE.match(agent or ""):
        raise OpsError(f"invalid agent name {agent!r}: use the agent's slug (lowercase letters, digits, dashes)")
    return agent


def project_slugs(root: Path, env: str, team: str | None) -> list[str]:
    """The catalog's team Scion projects (``--team``: just that team's)."""
    return sorted(factory.team_projects(factory.load_factory_projects(root, env), team))


def find_project(client: HubClient, slug: str) -> dict[str, Any]:
    project = client.find_project(slug)
    if project is None:
        raise OpsError(f"project '{slug}' does not exist on the hub (create it, then `esmeralda factory sync`)")
    return project


def find_agent(client: HubClient, slugs: list[str], agent: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """``(project, agent)`` for ``agent`` in one of the team projects ``slugs``."""
    _check_agent_name(agent)
    found: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for slug in slugs:
        project = client.find_project(slug)
        if project is None:
            continue
        try:
            found.append((project, client.get_agent(project["id"], agent)))
        except HubError as exc:
            if exc.status != 404:
                raise
    if not found:
        raise OpsError(f"agent '{agent}' not found in project(s) {', '.join(slugs)} (deleted, or another --team?)")
    if len(found) > 1:
        names = ", ".join(p.get("slug", "") for p, _ in found)
        raise OpsError(f"agent '{agent}' exists in several projects ({names}): pass --team")
    return found[0]


def agent_summary(agent: dict[str, Any]) -> dict[str, Any]:
    config = agent.get("appliedConfig") if isinstance(agent.get("appliedConfig"), dict) else {}
    identity = config.get("gcpIdentity") if isinstance(config.get("gcpIdentity"), dict) else {}
    return {
        "id": agent.get("id") or "",
        "slug": agent.get("slug") or agent.get("name") or "",
        "template": agent.get("template") or "",
        "phase": agent.get("phase") or agent.get("status") or "",
        "activity": agent.get("activity") or "",
        "exit_code": agent.get("exitCode"),
        "exit_reason": agent.get("exitReason") or "",
        "message": agent.get("message") or "",
        "created": agent.get("created") or "",
        "created_by": agent.get("createdBy") or "",
        "ancestry": list(agent.get("ancestry") or []),
        "service_account": identity.get("serviceAccountEmail") or "",
        "model": config.get("model") or "",
        "task": config.get("task") or agent.get("taskSummary") or "",
        "model_calls": agent.get("currentModelCalls"),
        "turns": agent.get("currentTurns"),
    }


def _not_running(info: dict[str, Any]) -> bool:
    return (info.get("phase") or "").lower() not in ("running", "")


# ------------------------------------------------------------------------------------------
# logs / look
# ------------------------------------------------------------------------------------------


def logs(client: HubClient, slugs: list[str], agent: str, *, tail: int = 100) -> dict[str, Any]:
    project, data = find_agent(client, slugs, agent)
    info = agent_summary(data)
    runtime = str(data.get("runtime") or "")
    if runtime.startswith("managed:"):
        return {"project": project.get("slug"), "agent": info, "logs": "", "tail": tail,
                "note": "managed agents log to Cloud Logging, not agent.log"}
    try:
        text = client.agent_logs(project["id"], agent, tail=tail)
    except HubError as exc:
        raise OpsError(f"could not read agent.log of '{agent}' through the hub: {exc}") from exc
    lines = text.splitlines()
    if tail > 0 and len(lines) > tail:  # the broker does not always honour ?tail= (a stopped agent's file)
        text = "\n".join(lines[-tail:]) + "\n"
    return {"project": project.get("slug"), "agent": info, "tail": tail, "logs": text}


def look_command(lines: int = 0) -> list[str]:
    """What ``scion look --plain [-n N]`` runs in the agent's container (a read-only capture)."""
    cmd = ["tmux", "capture-pane", "-p"]
    if lines > 0:
        cmd += ["-S", f"-{lines}"]
    return cmd + ["-t", "scion"]


def keys_command(key: str = "Enter") -> list[str]:
    """Strict allowlisted ``tmux send-keys`` argv for answering an interactive confirmation prompt."""
    if key not in ALLOWED_KEYS:
        raise OpsError(f"unsupported key {key!r}: allowed keys are {', '.join(ALLOWED_KEYS)}")
    return ["tmux", "send-keys", "-t", "scion", key]


def preview_key(client: HubClient, slugs: list[str], agent: str, *, key: str = "Enter",
                lines: int = 40) -> dict[str, Any]:
    """Capture the running agent's terminal before asking an operator to confirm sending ``key``."""
    keys_command(key)
    project, data = find_agent(client, slugs, agent)
    info = agent_summary(data)
    if _not_running(info):
        raise OpsError(not_running_message(info))
    try:
        result = client.agent_exec(project["id"], agent, look_command(lines))
    except HubError as exc:
        raise OpsError(f"could not capture the terminal of '{agent}': {exc}") from exc
    if int(result.get("exitCode") or 0) != 0:
        first = next((ln.strip() for ln in str(result.get("output") or "").splitlines() if ln.strip()), "")
        raise OpsError(f"capturing the terminal of '{agent}' failed (exit {result.get('exitCode')}): {first}")
    return {
        "project": project.get("slug"),
        "project_id": project["id"],
        "agent": info,
        "key": key,
        "output": str(result.get("output") or ""),
        "sent": False,
    }


def send_key(client: HubClient, preview: dict[str, Any]) -> dict[str, Any]:
    """Send the allowlisted key from an already-captured ``preview`` (caller must verify human confirmation)."""
    key = str(preview["key"])
    agent = str(preview["agent"]["slug"])
    project_id = str(preview["project_id"])
    cmd = keys_command(key)
    try:
        result = client.agent_exec(project_id, agent, cmd)
    except HubError as exc:
        raise OpsError(f"could not send key {key!r} to '{agent}': {exc}") from exc
    if int(result.get("exitCode") or 0) != 0:
        first = next((ln.strip() for ln in str(result.get("output") or "").splitlines() if ln.strip()), "")
        raise OpsError(f"sending key {key!r} to '{agent}' failed (exit {result.get('exitCode')}): {first}")
    return {**preview, "sent": True}


def look(client: HubClient, slugs: list[str], agent: str, *, lines: int = 0) -> dict[str, Any]:
    project, data = find_agent(client, slugs, agent)
    info = agent_summary(data)
    base = {"project": project.get("slug"), "agent": info}
    if not _not_running(info):
        try:
            result = client.agent_exec(project["id"], agent, look_command(lines))
        except HubError as exc:
            if exc.status not in (404, 409) and "not running" not in str(exc).lower():
                raise OpsError(f"could not capture the terminal of '{agent}': {exc}") from exc
        else:
            if int(result.get("exitCode") or 0) != 0:
                first = next((ln.strip() for ln in str(result.get("output") or "").splitlines() if ln.strip()), "")
                raise OpsError(f"capturing the terminal of '{agent}' failed (exit {result.get('exitCode')}): {first}")
            return {**base, "running": True, "source": "terminal", "output": str(result.get("output") or "")}
    try:
        screen = client.agent_screen(project["id"], agent)
    except HubError:
        screen = {}
    if screen.get("content"):
        return {**base, "running": False, "source": "saved-screen", "captured_at": screen.get("capturedAt") or "",
                "truncated": bool(screen.get("truncated")), "output": str(screen["content"])}
    return {**base, "running": False, "source": "", "output": "", "message": not_running_message(info)}


def not_running_message(info: dict[str, Any]) -> str:
    why = info.get("phase") or "not running"
    for key in ("activity", "exit_reason"):
        if info.get(key) and info[key] not in why:
            why += f", {info[key]}"
    if info.get("exit_code") is not None:
        why += f", exit {info['exit_code']}"
    return (f"Agent '{info['slug']}' is not running ({why}), so it has no terminal to look at (look and attach "
            f"need a running agent). Use `esmeralda factory logs {info['slug']}` for its agent.log, or "
            f"`esmeralda factory inspect {info['slug']}` for a post-mortem of its session and workspace.")


# ------------------------------------------------------------------------------------------
# conversations
# ------------------------------------------------------------------------------------------


def _principal(pid: str, agents_by_id: dict[str, str], me: dict[str, Any]) -> str:
    if not pid:
        return ""
    if pid in agents_by_id:
        return f"agent:{agents_by_id[pid]}"
    if me.get("id") and pid == me.get("id"):
        return f"user:{me.get('email') or pid}"
    return f"user:{pid[:8]}"


def _sorted_messages(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(items, key=lambda m: str(m.get("createdAt") or ""))


def _message_row(m: dict[str, Any]) -> dict[str, Any]:
    return {"at": m.get("createdAt") or "", "type": m.get("type") or "", "sender": m.get("sender") or "",
            "recipient": m.get("recipient") or "", "msg": m.get("msg") or ""}


def conversations(client: HubClient, slugs: list[str], agent: str | None = None, *,
                  limit: int = 20) -> dict[str, Any]:
    """Conversations + messages, hub notifications, and each agent's initial task and creator."""
    me: dict[str, Any] = {}
    try:
        me = client.me()
    except HubError:
        pass
    if agent:
        project, _ = find_agent(client, slugs, agent)
        projects = [project]
    else:
        projects = [find_project(client, s) for s in slugs]
    out = []
    for project in projects:
        pid = project["id"]
        all_agents = client.list_agents(pid)
        by_id = {a.get("id", ""): a.get("slug") or a.get("name") or "" for a in all_agents}
        chosen = [a for a in all_agents if not agent or agent in (a.get("slug"), a.get("name"))]
        agent_id = chosen[0].get("id", "") if agent and chosen else ""
        rows = []
        for a in sorted(chosen, key=lambda a: str(a.get("created") or "")):
            info = agent_summary(a)
            info["created_by"] = _principal(info["created_by"], by_id, me)
            info["ancestry"] = [_principal(p, by_id, me) for p in info["ancestry"]]
            rows.append(info)
        convs, errors = [], []
        try:
            listed = client.list_conversations(pid, agent_id=agent_id)
        except HubError as exc:
            listed = []
            errors.append(_read_error("conversations", exc))
        for conv in listed:
            peer = conv.get("dmPeer") if isinstance(conv.get("dmPeer"), dict) else {}
            # this project's conversations, plus direct ones with one of its agents (DMs have no project)
            if conv.get("projectId") != pid and not (conv.get("projectId") is None and peer.get("id") in by_id):
                continue
            name = conv.get("displayName") or conv.get("threadName") or (
                f"@{peer.get('name') or by_id.get(peer.get('id', ''), '')}" if peer else conv.get("id", ""))
            msgs: list[dict[str, Any]] = []
            if conv.get("id"):
                try:
                    msgs = client.conversation_messages(conv["id"], limit=limit)
                except HubError as exc:
                    errors.append(_read_error(f"messages of {name}", exc))
            convs.append({"id": conv.get("id") or "", "name": name, "kind": conv.get("kind") or "",
                          "last_activity": conv.get("lastActivityAt") or "",
                          "messages": [_message_row(m) for m in _sorted_messages(msgs)]})
        try:
            notes = client.list_messages(pid, agent_id=agent_id, limit=limit)
        except HubError as exc:
            notes = []
            errors.append(_read_error("hub notifications", exc))
        out.append({"project": project.get("slug"), "agents": rows, "conversations": convs,
                    "notifications": [_message_row(m) for m in _sorted_messages(notes)], "errors": errors})
    return {"agent": agent or "", "limit": limit, "projects": out}


def _read_error(what: str, exc: HubError) -> str:
    if exc.status in (401, 403):
        return (f"{what}: not readable with these credentials (HTTP {exc.status}); a Scion access token needs the "
                "inbox:read scope (create one with it in the hub UI), or use --auth iap as yourself")
    return f"{what}: {exc}"


# ------------------------------------------------------------------------------------------
# inspect (IAP SSH to the hub VM; docker cp / docker logs only)
# ------------------------------------------------------------------------------------------

# Runs on the hub VM as `bash -s -- <agent> <project slug or ""> <1|0 workspace>`. It only lists
# containers, reads their logs and copies files out of them (`docker cp` works on stopped
# containers); git runs on a throwaway copy under /tmp with the copy's config replaced, so nothing in
# the agent's repository can run code. The result goes to stdout as a base64 tar.gz between markers.
REMOTE_SCRIPT = r"""
set -uo pipefail
agent="$1"; project="${2:-}"; with_ws="${3:-1}"
filters=(--filter "label=scion.agent=true" --filter "label=scion.name=$agent")
if [ -n "$project" ]; then filters+=(--filter "label=scion.project=$project"); fi
mapfile -t rows < <(sudo docker ps -a "${filters[@]}" \
  --format '{{.Names}}|{{.State}}|{{.Status}}|{{.Label "scion.project"}}|{{.Image}}')
if [ "${#rows[@]}" -eq 0 ]; then echo "ESMERALDA-ERROR no container for agent '$agent' on this hub" >&2; exit 3; fi
if [ "${#rows[@]}" -gt 1 ]; then echo "ESMERALDA-ERROR several containers named '$agent': pass --team" >&2; exit 4; fi
IFS='|' read -r name state status cproject image <<< "${rows[0]}"
tmp="$(mktemp -d /tmp/esmeralda-inspect.XXXXXX)"
trap 'rm -rf "$tmp"' EXIT
out="$tmp/out"; mkdir -p "$out/gemini" "$out/scion" "$out/git"
printf 'name=%s\nstate=%s\nstatus=%s\nproject=%s\nimage=%s\n' "$name" "$state" "$status" "$cproject" "$image" \
  > "$out/container.txt"
sudo docker logs --timestamps --tail 3000 "$name" > "$out/docker.log" 2>&1 || true
# gemini-cli session history (chats/*.jsonl, logs.json, tool outputs); never settings or secrets.
# The path below is gemini-cli's session dir inside the agent container (not local agent state); the
# maintainers' pre-push leak scan allowlists this exact line in this file only.
sudo docker cp "$name:/home/scion/.gemini/tmp" - 2>/dev/null | tar -x -C "$out/gemini" 2>/dev/null || true
for f in task.md session-metrics.json; do
  sudo docker cp "$name:/home/scion/.scion/$f" - 2>/dev/null | tar -x -C "$out/scion" 2>/dev/null || true
done
if [ "$with_ws" = "1" ]; then
  ws="$tmp/ws"; mkdir -p "$ws"
  sudo docker cp "$name:/workspace" - 2>/dev/null | tar -x -C "$ws" --exclude=.venv --exclude=node_modules \
    --exclude=.terraform --exclude=__pycache__ --exclude=.pytest_cache --exclude=.mypy_cache --exclude=.ruff_cache \
    2>/dev/null || true
  repo="$ws/workspace"
  if [ -d "$repo/.git" ]; then
    cfg="$repo/.git/config"
    fmt="$(git config -f "$cfg" --get core.repositoryformatversion 2>/dev/null || echo 0)"
    objfmt="$(git config -f "$cfg" --get extensions.objectformat 2>/dev/null || true)"
    printf '[core]\n\trepositoryformatversion = %s\n\tbare = false\n' "$fmt" > "$cfg"
    if [ -n "$objfmt" ]; then printf '[extensions]\n\tobjectformat = %s\n' "$objfmt" >> "$cfg"; fi
    rm -f "$repo/.git/info/attributes"
    export HOME="$tmp" GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_TERMINAL_PROMPT=0
    g() { git -C "$repo" -c core.hooksPath=/dev/null -c core.fsmonitor=false -c safe.directory='*' "$@"; }
    g status --branch --porcelain=v1 > "$out/git/status.txt" 2>&1 || true
    g log --all --decorate --date=iso-strict --format='%h %ad%d %s' -n 50 > "$out/git/log.txt" 2>&1 || true
    g stash list > "$out/git/stash.txt" 2>&1 || true
    g add -A -N > /dev/null 2>&1 || true
    g diff --no-ext-diff --no-textconv --stat HEAD > "$out/git/diff-stat.txt" 2>&1 || true
    g diff --no-ext-diff --no-textconv HEAD > "$out/git/diff.patch" 2>&1 || true
    base=""
    for b in origin/HEAD origin/main origin/master; do
      if g rev-parse -q --verify "$b" > /dev/null 2>&1; then base="$b"; break; fi
    done
    if [ -n "$base" ]; then
      echo "$base" > "$out/git/base.txt"
      g log --oneline "$base..HEAD" > "$out/git/commits.txt" 2>&1 || true
      g diff --no-ext-diff --no-textconv "$base" HEAD > "$out/git/committed.patch" 2>&1 || true
    fi
  elif [ -e "$repo/.git" ]; then
    echo "/workspace/.git is not a directory (a git worktree whose repository is outside the container)" \
      > "$out/git/README.txt"
  else
    echo "no git repository in /workspace" > "$out/git/README.txt"
  fi
fi
echo "ESMERALDA-INSPECT-BEGIN"
tar -C "$out" -czf - . | base64 -w0
echo
echo "ESMERALDA-INSPECT-END"
"""

Runner = Callable[[list[str], str, float], "subprocess.CompletedProcess[str]"]


def ssh_command(ctx: factory.Context, agent: str, project: str, with_workspace: bool) -> list[str]:
    remote = "bash -s -- " + " ".join(shlex.quote(a) for a in (agent, project, "1" if with_workspace else "0"))
    return ["gcloud", "compute", "ssh", ctx.instance, f"--zone={ctx.zone}", f"--project={ctx.factory_project}",
            "--tunnel-through-iap", "--quiet", f"--command={remote}"]


def _run(cmd: list[str], script: str, timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, input=script, capture_output=True, text=True, timeout=timeout, check=False)


def default_out_dir(agent: str, now: float | None = None) -> Path:
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now))
    return INSPECT_CACHE.expanduser() / agent / stamp


def _outside_repo(path: Path, root: Path) -> Path:
    resolved = path.expanduser().resolve()
    try:
        resolved.relative_to(root.resolve())
    except ValueError:
        return resolved
    raise OpsError(f"--out {path} is inside the repository: inspect copies stay outside it (default "
                   f"{INSPECT_CACHE}/<agent>/)")


def _extract(payload: str, dest: Path) -> None:
    try:
        data = base64.b64decode("".join(payload.split()), validate=True)
    except ValueError as exc:
        raise OpsError("the inspect payload from the hub VM is not valid base64") from exc
    dest.mkdir(parents=True, exist_ok=True)
    os.chmod(dest, 0o700)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        tar.extractall(dest, filter="data")


def inspect(root: Path, ctx: factory.Context, agent: str, *, team: str | None = None, out: str | None = None,
            with_workspace: bool = True, last: int = 15, runner: Runner | None = None,
            timeout: float = 900.0) -> dict[str, Any]:
    """Copy a stopped agent's session history and workspace git state; summarise them."""
    _check_agent_name(agent)
    slugs = project_slugs(root, ctx.env, team) if team else []
    ctx.require("instance", "zone", "factory_project")
    dest = _outside_repo(Path(out), root) if out else default_out_dir(agent)
    project = slugs[0] if len(slugs) == 1 else ""
    try:
        proc = (runner or _run)(ssh_command(ctx, agent, project, with_workspace), REMOTE_SCRIPT, timeout)
    except FileNotFoundError as exc:
        raise OpsError("gcloud not found: inspect reaches the hub VM over `gcloud compute ssh --tunnel-through-iap`") \
            from exc
    except subprocess.TimeoutExpired as exc:
        raise OpsError(f"inspect timed out after {timeout:.0f}s (try --no-workspace)") from exc
    stdout, stderr = proc.stdout or "", proc.stderr or ""
    marker = next((ln for ln in stderr.splitlines() if ln.startswith("ESMERALDA-ERROR ")), "")
    if marker:
        raise OpsError(marker[len("ESMERALDA-ERROR "):])
    if BEGIN not in stdout or END not in stdout:
        tail = " ".join(stderr.strip().splitlines()[-3:])[:400]
        raise OpsError(f"inspect over IAP SSH to {ctx.instance} failed (exit {proc.returncode}): {tail or 'no output'}")
    _extract(stdout.split(BEGIN, 1)[1].split(END, 1)[0], dest)
    summary = summarize(dest, last=last)
    (dest / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return {"agent": agent, "out": str(dest), "workspace": with_workspace, **summary}


# -- summary ---------------------------------------------------------------------------------


def _read_kv(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    pairs = (ln.split("=", 1) for ln in path.read_text(encoding="utf-8", errors="replace").splitlines() if "=" in ln)
    return {k: v for k, v in pairs}


def _args_preview(args: Any, limit: int = 160) -> str:
    if not isinstance(args, dict):
        return ""
    for key in ("command", "file_path", "absolute_path", "path", "pattern", "query", "url", "name", "description"):
        if args.get(key):
            text = " ".join(str(args[key]).split())
            return text if len(text) <= limit else text[: limit - 1] + "…"
    return ""


def summarize_session(lines: list[str], *, last: int = 15) -> dict[str, Any]:
    """Model calls, tokens, tool calls and pending calls from a gemini-cli ``session-*.jsonl``.

    The file appends a record each time a message changes (a tool call goes ``scheduled`` ->
    ``success``), so the last record of each message id wins.
    """
    order: list[str] = []
    records: dict[str, dict[str, Any]] = {}
    session: dict[str, Any] = {}
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict) or "$set" in rec:
            continue
        if "sessionId" in rec and "type" not in rec:
            session = rec
            continue
        mid = str(rec.get("id") or "")
        if not mid:
            continue
        if mid not in records:
            order.append(mid)
        records[mid] = rec
    model, tokens, calls, user_msgs = 0, Counter(), [], 0
    last_text = ""
    for mid in order:
        rec = records[mid]
        if rec.get("type") == "gemini":
            model += 1
            for k, v in (rec.get("tokens") or {}).items():
                if isinstance(v, int):
                    tokens[k] += v
            if isinstance(rec.get("content"), str) and rec["content"].strip():
                last_text = rec["content"].strip()
            for call in rec.get("toolCalls") or []:
                if isinstance(call, dict):
                    calls.append({"at": call.get("timestamp") or rec.get("timestamp") or "",
                                  "tool": call.get("name") or "", "status": call.get("status") or "",
                                  "args": _args_preview(call.get("args"))})
        elif rec.get("type") == "user":
            content = rec.get("content")
            if not (isinstance(content, list) and content and all("functionResponse" in c for c in content
                                                                   if isinstance(c, dict))):
                user_msgs += 1
    pending = [c for c in calls if c["status"] not in DONE_STATUSES]
    return {
        "session_id": session.get("sessionId") or "",
        "started": session.get("startTime") or "",
        "model_calls": model,
        "tokens": dict(tokens),
        "user_messages": user_msgs,
        "tool_calls": len(calls),
        "tools": dict(Counter(c["tool"] for c in calls).most_common()),
        "tool_statuses": dict(Counter(c["status"] for c in calls).most_common()),
        "last_actions": calls[-last:] if last > 0 else [],
        "pending": pending,
        "awaiting_confirmation": [c for c in pending if c["status"] in CONFIRM_STATUSES],
        "last_model_text": last_text[-600:],
    }


def _docker_log_facts(text: str) -> dict[str, Any]:
    # The container log is mostly the TUI redrawn by tmux; only sciontool's own exit line is reliable.
    lines = text.splitlines()
    exit_line = next((ln for ln in reversed(lines) if "Exiting with code" in ln), "")
    return {"exit": exit_line.split("INFO:", 1)[-1].strip() if exit_line else ""}


def summarize(dest: Path, *, last: int = 15) -> dict[str, Any]:
    container = _read_kv(dest / "container.txt")
    sessions = sorted(p for p in (dest / "gemini").rglob("session-*.json*") if p.parent.name == "chats")
    per_session = []
    for path in sessions:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        if path.suffix == ".json":  # older gemini-cli: one JSON document per session
            try:
                doc = json.loads("\n".join(lines))
                lines = [json.dumps(m) for m in doc.get("messages") or []]
            except (ValueError, AttributeError):
                lines = []
        per_session.append({"file": str(path.relative_to(dest)), **summarize_session(lines, last=last)})
    git_dir = dest / "git"

    def read(name: str) -> str:
        p = git_dir / name
        return p.read_text(encoding="utf-8", errors="replace") if p.is_file() else ""

    status_lines = [ln for ln in read("status.txt").splitlines() if ln and not ln.startswith("##")]
    branch = next((ln[3:] for ln in read("status.txt").splitlines() if ln.startswith("## ")), "")
    changed = [ln for ln in status_lines if not ln.startswith("!!")]
    metrics: Any = {}
    if (dest / "scion" / "session-metrics.json").is_file():
        try:
            metrics = json.loads((dest / "scion" / "session-metrics.json").read_text(encoding="utf-8"))
        except ValueError:
            metrics = {}
    docker_log = dest / "docker.log"
    return {
        "container": container,
        "sessions": per_session,
        "session_metrics": metrics,
        "docker": _docker_log_facts(docker_log.read_text(encoding="utf-8", errors="replace"))
        if docker_log.is_file() else {},
        "git": {
            "note": read("README.txt").strip(),
            "branch": branch,
            "changed_files": changed,
            "commits_ahead": [ln for ln in read("commits.txt").splitlines() if ln],
            "base": read("base.txt").strip(),
            "diff_stat": read("diff-stat.txt").strip().splitlines()[-1:] if read("diff-stat.txt").strip() else [],
        },
    }


# ------------------------------------------------------------------------------------------
# formatting
# ------------------------------------------------------------------------------------------


def _short(text: str, limit: int) -> str:
    text = text.strip()
    return text if limit <= 0 or len(text) <= limit else text[: limit - 1] + "…"


def _agent_line(info: dict[str, Any]) -> str:
    bits = [info.get("phase") or "?"]
    if info.get("activity"):
        bits.append(info["activity"])
    if info.get("exit_reason"):
        bits.append(info["exit_reason"])
    if info.get("exit_code") is not None:
        bits.append(f"exit {info['exit_code']}")
    return f"{info['slug']} ({', '.join(bits)})"


def format_logs(data: dict[str, Any]) -> str:
    head = f"📜 agent.log of {_agent_line(data['agent'])} in project {data['project']}"
    if data.get("note"):
        return f"{head}\n{data['note']}"
    body = data["logs"]
    return f"{head}{' (last ' + str(data['tail']) + ' lines)' if data['tail'] else ''}\n{body.rstrip()}" if body \
        else f"{head}\n(agent.log is empty)"


def format_look(data: dict[str, Any]) -> str:
    if data["source"] == "terminal":
        return data["output"].rstrip()
    if data["source"] == "saved-screen":
        note = (f"Agent '{data['agent']['slug']}' is {data['agent']['phase']}: showing its screen saved at "
                f"{data.get('captured_at')}{' (truncated)' if data.get('truncated') else ''}.")
        return f"{note}\n{data['output'].rstrip()}"
    return f"⏹️  {data['message']}"


def format_keys(data: dict[str, Any]) -> str:
    slug = data["agent"]["slug"]
    key = data["key"]
    head = f"🖥️  Terminal of {_agent_line(data['agent'])} in project {data['project']}"
    body = data["output"].rstrip() or "(terminal is empty)"
    if data.get("sent"):
        tail = f"✅ Sent key '{key}' to '{slug}'."
    elif data.get("cancelled"):
        tail = f"⏹️  Cancelled: nothing sent to '{slug}'."
    else:
        tail = (f"ℹ️  Preview only (nothing sent). Inspect the pending command above, then re-run "
                f"with --confirm on an interactive terminal to send '{key}'.")
    return f"{head}\n{body}\n\n{tail}"


def format_conversations(data: dict[str, Any], *, full: bool = False) -> str:
    limit = 0 if full else TASK_PREVIEW
    lines: list[str] = []
    for p in data["projects"]:
        lines.append(f"💬 Project {p['project']}")
        lines.append(f"Agents ({len(p['agents'])}): delegation happens through each agent's initial task, "
                     "not through chat")
        for a in p["agents"]:
            chain = " → ".join([*a["ancestry"], a["slug"]]) if a["ancestry"] else a["slug"]
            lines.append(f"  • {_agent_line(a)} [{a['template'] or 'no template'}] created {a['created']} by "
                         f"{a['created_by'] or '?'}")
            if a["ancestry"]:
                lines.append(f"    lineage: {chain}")
            if a["task"]:
                task = _short(a["task"], limit).replace("\n", "\n      ")
                lines.append(f"    task: {task}")
        if p["conversations"]:
            lines.append(f"Conversations ({len(p['conversations'])}):")
            for c in p["conversations"]:
                lines.append(f"  # {c['name']} ({c['kind']}, {len(c['messages'])} message(s), conv:{c['id']})")
                for m in c["messages"]:
                    lines.append(f"    [{m['at']}] {m['sender']}: {_short(m['msg'], 0 if full else 300)}")
        elif not p.get("errors"):
            lines.append("Conversations: none (the chat is empty: the agents were briefed through their task)")
        if p["notifications"]:
            lines.append(f"Hub notifications to you ({len(p['notifications'])}):")
            for m in p["notifications"]:
                lines.append(f"  [{m['at']}] {m['type']} {m['sender']} → {m['recipient']}: "
                             f"{_short(m['msg'], 0 if full else 200)}")
        for err in p.get("errors") or []:
            lines.append(f"⚠️  {err}")
    return "\n".join(lines)


def format_inspect(data: dict[str, Any]) -> str:
    c = data.get("container") or {}
    lines = [f"🔎 Post-mortem of {data['agent']} (container {c.get('name', '?')}: {c.get('status') or c.get('state')})",
             f"Copied to {data['out']} (read only: docker cp + docker logs; nothing was started or changed)"]
    docker = data.get("docker") or {}
    if docker.get("exit"):
        lines.append(f"Exit: {docker['exit']}")
    for s in data.get("sessions") or []:
        tok = s["tokens"]
        lines.append(f"Session {s['session_id'] or s['file']}: {s['model_calls']} model response(s), "
                     f"{s['tool_calls']} tool call(s), tokens in {tok.get('input', 0)} / cached "
                     f"{tok.get('cached', 0)} / out {tok.get('output', 0)}")
        if s["tools"]:
            lines.append("  tools: " + ", ".join(f"{k} {v}" for k, v in s["tools"].items()))
        if s["last_actions"]:
            lines.append(f"  last {len(s['last_actions'])} action(s):")
            for a in s["last_actions"]:
                lines.append(f"    [{a['at']}] {a['tool']} ({a['status']}) {a['args']}")
        for a in s["awaiting_confirmation"]:
            lines.append(f"  ⚠️  waiting for confirmation: {a['tool']} {a['args']}")
        others = [a for a in s["pending"] if a not in s["awaiting_confirmation"]]
        for a in others:
            lines.append(f"  ⏸️  never finished ({a['status']}): {a['tool']} {a['args']}")
        if s["last_model_text"]:
            lines.append(f"  last model text: {_short(s['last_model_text'], 300)}")
    if not data.get("sessions"):
        lines.append("No gemini-cli session history in the container.")
    git = data.get("git") or {}
    if not data.get("workspace"):
        lines.append("Workspace: skipped (--no-workspace)")
    elif git.get("note"):
        lines.append(f"Workspace: {git['note']}")
    else:
        lines.append(f"Workspace: {git.get('branch') or '?'}; {len(git.get('changed_files') or [])} changed or new "
                     f"file(s); {len(git.get('commits_ahead') or [])} commit(s) ahead of {git.get('base') or 'origin'}")
        for f in (git.get("changed_files") or [])[:20]:
            lines.append(f"  {f}")
        if git.get("diff_stat"):
            lines.append(f"  {git['diff_stat'][0].strip()}")
        lines.append("  diff: git/diff.patch (uncommitted), git/committed.patch (commits ahead)")
    return "\n".join(lines)
