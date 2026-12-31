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

"""Make and the operator env file preserve explicit-empty authorization overrides."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
KEYS = ("ESMERALDA_MCP_ALLOWED_USER_DOMAINS", "ESMERALDA_MCP_ALLOWED_USER_AUDIENCES")


@pytest.mark.skipif(shutil.which("make") is None, reason="requires GNU make")
@pytest.mark.parametrize(("file_value", "env_value", "command_value", "expected"), [
    (None, None, None, "UNSET"), ("file.example", None, None, "file.example"),
    ("file.example", "env.example", None, "env.example"), ("file.example", "", None, ""),
    ("", None, None, ""), ("file.example", "env.example", "command.example", "command.example"),
])
def test_make_exports_operator_overrides(tmp_path, file_value, env_value, command_value, expected):
    env_file = tmp_path / "env"
    probe = tmp_path / "probe.mk"
    probe.write_text("print-authz:\n\t@printf '%s\\n' " +
                     " ".join('"$$' + '{' + key + '-UNSET}"' for key in (*KEYS, "ESMERALDA_ALERT_EMAIL")) + "\n")
    env_file.write_text("ESMERALDA_ALERT_EMAIL=file-alert@example.org\n" + (
        "" if file_value is None else "\n".join(f"{key}={file_value}" for key in KEYS) + "\n"
    ))
    environ = {k: v for k, v in os.environ.items() if k not in KEYS}
    environ.update(ESMERALDA_ENV_FILE=str(env_file), ESMERALDA_ALERT_EMAIL="env-alert@example.org")
    if env_value is not None:
        environ.update(dict.fromkeys(KEYS, env_value))
    command = ["make", "--no-print-directory", "-f", str(ROOT / "Makefile"), "-f", str(probe), "print-authz"]
    if command_value is not None:
        command.extend(f"{key}={command_value}" for key in KEYS)
    result = subprocess.run(command, cwd=ROOT, env=environ, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [expected, expected, "env-alert@example.org"]
