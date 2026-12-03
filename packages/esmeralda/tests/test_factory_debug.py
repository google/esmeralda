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

"""``esmeralda factory logs | look | conversations | inspect`` against a fake hub and a fake SSH runner."""

from __future__ import annotations

import base64
import contextlib
import io
import json
import subprocess
import tarfile
import urllib.parse
from pathlib import Path

import httpx
import pytest

from esmeralda import cli
from esmeralda.ops import envfile, factory, factory_debug, scion_hub
from esmeralda.ops.repo import OpsError
from esmeralda.ops.scion_hub import HubClient

PUBLIC = "https://hub.example.test"
TOKEN = "scion_pat_" + "y" * 24  # synthetic
PID = "pid-garimpo-builders"
ME = "user-0001-camila"
LEAD = {"id": "agent-lead-1", "slug": "lead-42", "template": "esmeralda-lead", "phase": "stopped",
        "exitCode": 10, "exitReason": "limits_exceeded", "created": "2026-01-10T10:00:00Z", "createdBy": ME,
        "ancestry": [ME], "appliedConfig": {"task": "Plan issue #42 and dispatch one builder per slice.",
                                            "gcpIdentity": {"serviceAccountEmail": "fa-gp-lead-dev@x.example"}}}
BUILDER = {"id": "agent-bld-1", "slug": "bld-42", "template": "esmeralda-builder", "phase": "running",
           "activity": "working", "created": "2026-01-10T10:02:00Z", "createdBy": "agent-lead-1",
           "ancestry": [ME, "agent-lead-1"], "appliedConfig": {"task": "Implement slice 1/1 of issue #42."}}


@pytest.fixture(autouse=True)
def _no_user_env_file(tmp_path, monkeypatch):
    monkeypatch.setenv(envfile.ENV_FILE_VAR, str(tmp_path / "no-such-env-file"))


@pytest.fixture
def root(tmp_path: Path) -> Path:
    repo_root = tmp_path / "repo"
    (repo_root / "infrastructure" / "live").mkdir(parents=True)
    (repo_root / "infrastructure" / "live" / "root.hcl").write_text("# test checkout\n")
    resolved = repo_root / "catalog" / ".resolved"
    resolved.mkdir(parents=True)
    projects = {"garimpo-builders": {"team": "garimpo", "default_cost_center": "cc-garimpo",
                                     "agents": {"esmeralda-lead": "fa-gp-lead-dev"}},
                "cx-factory": {"team": "cx", "default_cost_center": "cc-cx", "agents": {}}}
    (resolved / "dev.json").write_text(json.dumps({"factory_agents": {}, "factory_projects": projects}))
    return repo_root


def _ctx(**kw) -> factory.Context:
    base = dict(env="dev", hub_url=PUBLIC, instance="scion-hub-test", zone="us-central1-c",
                factory_project="esm-dev-factory-mock")
    base.update(kw)
    return factory.Context(**base)


class FakeHub:
    """The hub's read API for debugging; records every request so tests can assert no writes."""

    def __init__(self) -> None:
        self.agents = {PID: [dict(LEAD), dict(BUILDER)]}
        self.requests: list[httpx.Request] = []
        self.screen: dict | None = None
        self.exec_exit = 0
        self.exec_commands: list[list[str]] = []

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:  # noqa: C901 (a router)
        self.requests.append(request)
        path, method = request.url.path, request.method
        q = dict(urllib.parse.parse_qsl(request.url.query.decode()))
        ok = lambda data, code=200: httpx.Response(code, json=data)  # noqa: E731
        if path == "/api/v1/auth/me":
            return ok({"user": {"id": ME, "email": "camila.rocha@example.com"}})
        if path == "/api/v1/projects":
            known = {"garimpo-builders": PID, "cx-factory": "pid-cx-factory"}
            slug = q.get("slug", "")
            return ok({"projects": [{"id": known[slug], "slug": slug}] if slug in known else []})
        parts = path.split("/")
        if path.startswith("/api/v1/projects/") and len(parts) >= 6 and parts[5] == "agents":
            agents = self.agents.get(parts[4], [])
            if len(parts) == 6:
                return ok({"agents": agents})
            agent = next((a for a in agents if parts[6] in (a["slug"], a["id"])), None)
            if agent is None:
                return ok({"error": {"code": "not_found", "message": "agent not found"}}, 404)
            if len(parts) == 7:
                return ok(agent)
            if parts[7] == "logs":
                lines = [f"line {i}" for i in range(1, 6)]
                tail = int(q.get("tail", 0))
                return ok({"logs": "\n".join(lines[-tail:] if tail else lines) + "\n"})
            if parts[7] == "exec" and method == "POST":
                if agent["phase"] != "running":
                    return ok({"error": {"code": "agent_not_running", "message": "agent is not running"}}, 409)
                body = json.loads(request.content)
                self.exec_commands.append(list(body["command"]))
                assert body["command"][:2] in (["tmux", "capture-pane"], ["tmux", "send-keys"])
                if body["command"][:2] == ["tmux", "send-keys"]:
                    return ok({"output": "", "exitCode": self.exec_exit})
                return ok({"output": "> working on slice 1\n", "exitCode": self.exec_exit})
            if parts[7] == "screen":
                return ok(self.screen) if self.screen else ok({"error": {"message": "no saved screen"}}, 404)
        if path == "/api/v1/conversations":
            return ok({"conversations": [
                {"id": "conv-1", "projectId": PID, "kind": "group", "displayName": "general"},
                {"id": "conv-other", "projectId": "pid-elsewhere", "kind": "group", "displayName": "elsewhere"},
                {"id": "conv-dm", "kind": "direct", "dmPeer": {"kind": "agent", "id": "agent-lead-1"}},
            ]})
        if path.startswith("/api/v1/conversations/") and path.endswith("/messages"):
            if parts[4] == "conv-dm":
                return ok({"items": [
                    {"createdAt": "2026-01-10T10:05:00Z", "sender": "agent:lead-42", "msg": "plan ready"},
                    {"createdAt": "2026-01-10T10:01:00Z", "sender": "user:camila", "msg": "go"}]})
            return ok({"items": []})
        if path == "/api/v1/messages":
            assert q.get("project") == PID
            return ok({"items": [{"createdAt": "2026-01-10T10:30:00Z", "type": "state-change",
                                  "sender": "agent:lead-42", "recipient": "user:camila",
                                  "msg": "LIMITS_EXCEEDED: max_model_calls"}]})
        return ok({"error": {"message": f"no route {method} {path}"}}, 404)

    def writes(self) -> list[str]:
        bad = [f"{r.method} {r.url.path}" for r in self.requests
               if r.method != "GET" and not r.url.path.endswith("/exec")]
        bad.extend(" ".join(cmd) for cmd in self.exec_commands if cmd[:2] != ["tmux", "capture-pane"])
        return bad


def _client(hub: FakeHub) -> HubClient:
    return HubClient(PUBLIC, scion_hub.UatAuth(TOKEN), public_url=PUBLIC, transport=hub.transport())


SLUGS = ["cx-factory", "garimpo-builders"]

# ------------------------------------------------------------------------------------------
# logs / look
# ------------------------------------------------------------------------------------------


def test_logs_reads_agent_log_through_the_hub():
    hub = FakeHub()
    data = factory_debug.logs(_client(hub), SLUGS, "lead-42", tail=2)
    assert data["project"] == "garimpo-builders" and data["logs"] == "line 4\nline 5\n"
    assert hub.requests[-1].url.path == f"/api/v1/projects/{PID}/agents/lead-42/logs"
    assert "limits_exceeded" in factory_debug.format_logs(data)
    assert hub.writes() == []


def test_unknown_agent_and_bad_names_are_clear_errors():
    hub = FakeHub()
    with pytest.raises(OpsError, match="not found in project"):
        factory_debug.logs(_client(hub), SLUGS, "nobody")
    with pytest.raises(OpsError, match="invalid agent name"):
        factory_debug.logs(_client(hub), SLUGS, "../etc")


def test_look_captures_the_terminal_of_a_running_agent():
    hub = FakeHub()
    data = factory_debug.look(_client(hub), SLUGS, "bld-42", lines=50)
    assert data["running"] and data["output"] == "> working on slice 1\n"
    exec_req = next(r for r in hub.requests if r.url.path.endswith("/exec"))
    assert json.loads(exec_req.content)["command"] == ["tmux", "capture-pane", "-p", "-S", "-50", "-t", "scion"]
    hub.exec_exit = 1
    with pytest.raises(OpsError, match="exit 1"):
        factory_debug.look(_client(hub), SLUGS, "bld-42")


def test_look_on_a_stopped_agent_explains_and_never_execs():
    hub = FakeHub()
    data = factory_debug.look(_client(hub), SLUGS, "lead-42")
    assert not data["running"] and data["output"] == ""
    text = factory_debug.format_look(data)
    assert "not running" in text and "limits_exceeded" in text and "factory inspect lead-42" in text
    assert not any(r.url.path.endswith("/exec") for r in hub.requests)
    hub.screen = {"content": "saved screen", "capturedAt": "2026-01-10T11:00:00Z", "phase": "suspended"}
    saved = factory_debug.look(_client(hub), SLUGS, "lead-42")
    assert saved["source"] == "saved-screen" and "saved screen" in factory_debug.format_look(saved)


# ------------------------------------------------------------------------------------------
# conversations
# ------------------------------------------------------------------------------------------


def test_conversations_show_tasks_creators_messages_and_notifications():
    hub = FakeHub()
    data = factory_debug.conversations(_client(hub), ["garimpo-builders"])
    project = data["projects"][0]
    lead, builder = project["agents"]
    assert lead["created_by"] == "user:camila.rocha@example.com" and lead["task"].startswith("Plan issue #42")
    assert builder["created_by"] == "agent:lead-42"
    assert builder["ancestry"] == ["user:camila.rocha@example.com", "agent:lead-42"]
    names = [c["name"] for c in project["conversations"]]
    assert names == ["general", "@lead-42"], "conversations of other projects are left out"
    dm = project["conversations"][1]
    assert [m["msg"] for m in dm["messages"]] == ["go", "plan ready"], "chronological"
    assert project["notifications"][0]["type"] == "state-change"
    text = factory_debug.format_conversations(data)
    assert "initial task" in text and "lineage: user:camila.rocha@example.com → agent:lead-42 → bld-42" in text
    assert hub.writes() == []


def test_conversations_for_one_agent_and_an_empty_chat():
    hub = FakeHub()
    data = factory_debug.conversations(_client(hub), SLUGS, "bld-42", limit=5)
    project = data["projects"][0]
    assert [a["slug"] for a in project["agents"]] == ["bld-42"]
    conv_req = next(r for r in hub.requests if r.url.path == "/api/v1/conversations")
    assert dict(urllib.parse.parse_qsl(conv_req.url.query.decode()))["agent_id"] == "agent-bld-1"
    project["conversations"] = []
    assert "the chat is empty" in factory_debug.format_conversations(data)


def test_conversations_without_inbox_scope_still_show_tasks():
    hub = FakeHub()
    original = hub.handle

    def refuse_inbox(request: httpx.Request) -> httpx.Response:
        if request.url.path in ("/api/v1/conversations", "/api/v1/messages"):
            hub.requests.append(request)
            return httpx.Response(403, json={"error": {"message": "Insufficient permissions"}})
        return original(request)

    client = HubClient(PUBLIC, scion_hub.UatAuth(TOKEN), transport=httpx.MockTransport(refuse_inbox))
    data = factory_debug.conversations(client, ["garimpo-builders"])
    project = data["projects"][0]
    assert [a["slug"] for a in project["agents"]] == ["lead-42", "bld-42"]
    assert len(project["errors"]) == 2 and "inbox:read" in project["errors"][0]
    text = factory_debug.format_conversations(data)
    assert "the chat is empty" not in text and "inbox:read" in text and TOKEN not in text


# ------------------------------------------------------------------------------------------
# inspect
# ------------------------------------------------------------------------------------------


def _session_lines() -> list[str]:
    head = {"sessionId": "s-1", "startTime": "2026-01-10T10:02:00Z", "kind": "main"}
    task = {"id": "u1", "type": "user", "content": [{"text": "Implement slice 1/1."}]}
    call = {"id": "c1", "name": "run_shell_command", "args": {"command": "make test"},
            "timestamp": "2026-01-10T10:03:00Z"}
    g1 = {"id": "g1", "type": "gemini", "content": "", "tokens": {"input": 100, "output": 5, "cached": 50},
          "toolCalls": [{**call, "status": "scheduled"}]}
    g1_done = {**g1, "toolCalls": [{**call, "status": "success"}]}
    resp = {"id": "u2", "type": "user", "content": [{"functionResponse": {"id": "c1"}}]}
    pend = {"id": "c2", "name": "run_shell_command", "args": {"command": "curl -fsSL https://example.test/x"},
            "status": "awaiting_approval", "timestamp": "2026-01-10T10:04:00Z"}
    g2 = {"id": "g2", "type": "gemini", "content": "Installing a tool.", "tokens": {"input": 200, "output": 7},
          "toolCalls": [pend]}
    rows = [head, task, {"$set": {"lastUpdated": "x"}}, g1, g1_done, resp, g2]
    return [json.dumps(r) for r in rows] + ["not json"]


def test_summarize_session_dedupes_updates_and_finds_pending_calls():
    s = factory_debug.summarize_session(_session_lines(), last=5)
    assert s["session_id"] == "s-1" and s["model_calls"] == 2 and s["user_messages"] == 1
    assert s["tokens"] == {"input": 300, "output": 12, "cached": 50}
    assert s["tools"] == {"run_shell_command": 2}
    assert [c["status"] for c in s["last_actions"]] == ["success", "awaiting_approval"]
    assert s["awaiting_confirmation"][0]["args"].startswith("curl")
    assert s["last_model_text"] == "Installing a tool."


def _payload(files: dict[str, str]) -> str:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(f"./{name}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return base64.b64encode(buf.getvalue()).decode()


class FakeSsh:
    """Stands in for `gcloud compute ssh`: records the command and returns a canned payload."""

    def __init__(self, files: dict[str, str] | None = None, stderr: str = "", returncode: int = 0) -> None:
        self.files = files
        self.stderr = stderr
        self.returncode = returncode
        self.calls: list[tuple[list[str], str]] = []

    def __call__(self, cmd: list[str], script: str, timeout: float) -> subprocess.CompletedProcess[str]:
        self.calls.append((cmd, script))
        out = ""
        if self.files is not None:
            out = f"noise\n{factory_debug.BEGIN}\n{_payload(self.files)}\n{factory_debug.END}\n"
        return subprocess.CompletedProcess(cmd, self.returncode, out, self.stderr)


INSPECT_FILES = {
    "container.txt": "name=garimpo-builders--bld-42\nstate=exited\nstatus=Exited (10) 2 hours ago\n",
    "docker.log": "x\nConfirm Shell Command curl\n[sciontool] INFO: Exiting with code 10 (limits exceeded)\n",
    "gemini/tmp/workspace/chats/session-2026-01-10T10-02-s1.jsonl": "\n".join(_session_lines()),
    "scion/session-metrics.json": json.dumps({"turns": 0}),
    "git/status.txt": "## scion/bld-42\n M infra/slo.tf\n?? notes.md\n",
    "git/base.txt": "origin/main\n",
    "git/commits.txt": "abc1234 fix slo\n",
    "git/diff-stat.txt": " 2 files changed, 3 insertions(+)\n",
    "git/diff.patch": "diff --git a/infra/slo.tf b/infra/slo.tf\n",
}


def test_inspect_copies_outside_the_repo_and_summarises(root, tmp_path):
    ssh = FakeSsh(INSPECT_FILES)
    out = tmp_path / "cache" / "bld-42"
    data = factory_debug.inspect(root, _ctx(), "bld-42", team="garimpo", out=str(out), runner=ssh)
    cmd, script = ssh.calls[0]
    assert cmd[:4] == ["gcloud", "compute", "ssh", "scion-hub-test"] and "--tunnel-through-iap" in cmd
    assert cmd[-1] == "--command=bash -s -- bld-42 garimpo-builders 1"
    # read only: lists, logs and copies; never starts, execs into, stops or removes a container
    for verb in ("docker start", "docker exec", "docker run", "docker stop", "docker rm", "docker restart",
                 "docker kill", "docker commit"):
        assert verb not in script
    assert "scion-token" not in script and "/secrets" not in script
    assert (out / "git" / "diff.patch").is_file() and (out / "summary.json").is_file()
    assert out.stat().st_mode & 0o077 == 0
    session = data["sessions"][0]
    assert session["model_calls"] == 2 and session["awaiting_confirmation"]
    assert data["docker"]["exit"] == "Exiting with code 10 (limits exceeded)"
    assert data["git"]["changed_files"] == [" M infra/slo.tf", "?? notes.md"]
    assert data["git"]["commits_ahead"] == ["abc1234 fix slo"]
    text = factory_debug.format_inspect(data)
    assert "waiting for confirmation" in text and "2 changed or new file(s)" in text and "read only" in text


def test_inspect_errors_are_clear(root, tmp_path):
    with pytest.raises(OpsError, match="inside the repository"):
        factory_debug.inspect(root, _ctx(), "bld-42", out=str(root / "tmp"), runner=FakeSsh(INSPECT_FILES))
    missing = FakeSsh(None, stderr="ESMERALDA-ERROR no container for agent 'bld-42' on this hub\n", returncode=3)
    with pytest.raises(OpsError, match="no container for agent"):
        factory_debug.inspect(root, _ctx(), "bld-42", out=str(tmp_path / "o"), runner=missing)
    broken = FakeSsh(None, stderr="ERROR: (gcloud.compute.ssh) failed to connect\n", returncode=255)
    with pytest.raises(OpsError, match="failed to connect"):
        factory_debug.inspect(root, _ctx(), "bld-42", out=str(tmp_path / "o"), runner=broken)
    with pytest.raises(OpsError, match="instance"):
        factory_debug.inspect(root, _ctx(instance=""), "bld-42", out=str(tmp_path / "o"), runner=missing)


def test_inspect_rejects_unsafe_tar_members(root, tmp_path):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        info = tarfile.TarInfo("../escape.txt")
        info.size = 1
        tar.addfile(info, io.BytesIO(b"x"))
    payload = base64.b64encode(buf.getvalue()).decode()

    def runner(cmd, script, timeout):
        return subprocess.CompletedProcess(cmd, 0, f"{factory_debug.BEGIN}\n{payload}\n{factory_debug.END}\n", "")

    with pytest.raises(tarfile.TarError):
        factory_debug.inspect(root, _ctx(), "bld-42", out=str(tmp_path / "o"), runner=runner)
    assert not (tmp_path / "escape.txt").exists()


def test_default_inspect_dir_is_the_user_cache():
    path = factory_debug.default_out_dir("bld-42", now=0)
    assert path.parts[-4:] == ("esmeralda", "factory-inspect", "bld-42", "19700101T000000Z")
    assert ".cache" in path.parts


# ------------------------------------------------------------------------------------------
# CLI
# ------------------------------------------------------------------------------------------


def test_cli_debug_commands_json_and_exit_codes(root, monkeypatch, capsys, tmp_path):
    hub = FakeHub()
    monkeypatch.setattr(factory, "load_context", lambda *a, **k: _ctx())

    @contextlib.contextmanager
    def fake_connect(ctx, auth="auto"):
        yield _client(hub)

    monkeypatch.setattr(factory, "connect", fake_connect)
    base = ["--env", "dev", "--repo", str(root)]
    assert cli.main(["factory", "logs", "lead-42", "--tail", "1", "--json", *base]) == 0
    assert json.loads(capsys.readouterr().out)["logs"] == "line 5\n"
    assert cli.main(["factory", "look", "lead-42", *base]) == 1
    assert "not running" in capsys.readouterr().out
    assert cli.main(["factory", "look", "bld-42", "--json", *base]) == 0
    assert json.loads(capsys.readouterr().out)["running"] is True
    assert cli.main(["factory", "conversations", "--team", "garimpo", "--json", *base]) == 0
    assert json.loads(capsys.readouterr().out)["projects"][0]["project"] == "garimpo-builders"
    assert cli.main(["factory", "logs", "nobody", "--json", *base]) == 2
    err = json.loads(capsys.readouterr().out)
    assert err["ok"] is False and "not found" in err["error"]

    ssh = FakeSsh(INSPECT_FILES)
    monkeypatch.setattr(factory_debug, "_run", ssh)
    assert cli.main(["factory", "inspect", "bld-42", "--out", str(tmp_path / "o"), "--no-workspace", *base]) == 0
    assert ssh.calls[0][0][-1].endswith(" 0")
    assert "Post-mortem of bld-42" in capsys.readouterr().out
    assert hub.writes() == []


def test_cli_help_lists_the_debug_commands():
    help_text = cli._parser()._subparsers._group_actions[0].choices["factory"].format_help()
    for cmd in ("logs", "look", "keys", "conversations", "inspect"):
        assert cmd in help_text


def test_keys_rejects_disallowed_key_and_stopped_agent():
    hub = FakeHub()
    with pytest.raises(OpsError, match="unsupported key"):
        factory_debug.keys_command("rm -rf /")
    with pytest.raises(OpsError, match="not running"):
        factory_debug.preview_key(_client(hub), SLUGS, "lead-42", key="Enter")
    assert hub.exec_commands == []


def test_cli_keys_preview_non_tty_refusal_cancel_and_confirmed_send(root, monkeypatch, capsys):
    hub = FakeHub()
    monkeypatch.setattr(factory, "load_context", lambda *a, **k: _ctx())

    @contextlib.contextmanager
    def fake_connect(ctx, auth="auto"):
        yield _client(hub)

    monkeypatch.setattr(factory, "connect", fake_connect)
    base = ["--env", "dev", "--repo", str(root)]

    # 1. Without --confirm: preview only, never sends tmux send-keys.
    assert cli.main(["factory", "keys", "bld-42", "--json", *base]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["sent"] is False and "working on slice 1" in preview["output"]
    assert hub.writes() == []

    # 2. With --confirm on non-TTY stdin: refuses (no unattended auto-approval).
    class _FakeStdin:
        def __init__(self, tty: bool) -> None:
            self._tty = tty

        def isatty(self) -> bool:
            return self._tty

    monkeypatch.setattr("sys.stdin", _FakeStdin(False))
    assert cli.main(["factory", "keys", "bld-42", "--confirm", "--json", *base]) == 2
    err = json.loads(capsys.readouterr().out)
    assert err["ok"] is False and "interactive terminal" in err["error"]
    assert hub.writes() == []

    # 3. With --confirm on TTY answering 'n': cancels without sending.
    monkeypatch.setattr("sys.stdin", _FakeStdin(True))
    monkeypatch.setattr("builtins.input", lambda _prompt: "n")
    assert cli.main(["factory", "keys", "bld-42", "--confirm", *base]) == 1
    out = capsys.readouterr().out
    assert "working on slice 1" in out and "Cancelled" in out
    assert hub.writes() == []

    # 4. With --confirm on TTY answering 'y': captures pane FIRST, then sends Enter.
    hub.exec_commands.clear()
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    assert cli.main(["factory", "keys", "bld-42", "--confirm", "--key", "Enter", *base]) == 0
    out = capsys.readouterr().out
    assert "working on slice 1" in out and "Sent key 'Enter'" in out
    assert hub.exec_commands == [
        ["tmux", "capture-pane", "-p", "-S", "-40", "-t", "scion"],
        ["tmux", "send-keys", "-t", "scion", "Enter"],
    ]
