"""The RULE 0 scan of commit messages: git's own text passes, a credential does not."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "check_secrets.sh"
COMMIT = "0123456789abcdef0123456789abcdef01234567"


def scan(tmp_path: Path, message: str) -> int:
    f = tmp_path / "msg"
    f.write_text(message)
    return subprocess.run(["bash", str(SCRIPT), "--message-file", str(f)], capture_output=True).returncode


@pytest.mark.parametrize(
    "message",
    [
        f'Revert "docs: x"\n\nThis reverts commit {COMMIT}.\n',
        f"fix: y\n\n(cherry picked from commit {COMMIT})\n",
        # `git commit -v`: the diff after the scissors line is not part of the message.
        "tests: a fixture\n# ------------------------ >8 ------------------------\n+KEY = '"
        + "ab" * 16
        + "'\n",
    ],
)
def test_git_s_own_text_passes(tmp_path: Path, message: str) -> None:
    assert scan(tmp_path, message) == 0


@pytest.mark.parametrize(
    "message",
    ["fix: z\n\nMQTT_PASSWORD=hunter22 was in the log\n", "fix: z\n\nthe key " + "ab" * 16 + "\n"],
)
def test_a_credential_in_a_message_fails(tmp_path: Path, message: str) -> None:
    assert scan(tmp_path, message) == 1
