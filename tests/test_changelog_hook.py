import os
import shutil
import subprocess
from pathlib import Path

import pytest

PROJECT = Path(__file__).resolve().parents[1]
BASE_LOG = "# История изменений\n\n## Предыдущая версия\n\n- Прежняя запись.\n"
CHANGED_FILE = "src/example.py"


def git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=check)


def write(repo: Path, name: str, text: str) -> None:
    (repo / name).write_text(text, encoding="utf-8")


@pytest.fixture
def hook_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "src").mkdir()
    for name in (
        ".githooks/pre-commit",
        ".githooks/post-commit",
        "tools/update_changelog.py",
        "tools/check_documentation.py",
    ):
        target = repo / name
        target.parent.mkdir(exist_ok=True)
        shutil.copy2(PROJECT / name, target)
    git(repo, "init", "-q")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "hooks@example.test")
    git(repo, "config", "commit.gpgsign", "false")
    write(repo, "CHANGELOG.md", BASE_LOG)
    write(repo, "README.md", "[История](CHANGELOG.md)\n")
    write(repo, "src/example.py", "published = False\n")
    write(repo, ".gitignore", "graphify-out/\n")
    git(repo, "add", ".")
    git(repo, "-c", "core.hooksPath=/dev/null", "commit", "-qm", "baseline")
    git(repo, "config", "core.hooksPath", ".githooks")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    write(
        bin_dir,
        "rms-memory",
        '#!/bin/sh\ncase "$1" in\n'
        'projects) printf "Code path: /fixture/AELEVMediaEngine\\n";;\n'
        'sync) echo "RMS checked"; test "${TEST_FAIL_RMS:-0}" = 0;;\n'
        "*) exit 1;;\nesac\n",
    )
    write(
        bin_dir,
        "graphify",
        '#!/bin/sh\necho "Graphify checked $1"\nmkdir -p graphify-out\n'
        "printf '{}\\n' > graphify-out/graph.json\n",
    )
    for name in ("rms-memory", "graphify"):
        (bin_dir / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.delenv("AELEV_MEDIA_CHANGELOG_ENTRY", raising=False)
    return repo


def test_precommit_updates_changelog_before_rms_and_graphify(
    hook_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = hook_repo
    note = "Редактор видит статус выпуска."
    monkeypatch.setenv("AELEV_MEDIA_CHANGELOG_ENTRY", note)
    write(repo, CHANGED_FILE, "published = True\n")
    git(repo, "add", CHANGED_FILE)
    result = git(repo, "commit", "-m", "provided")
    output = result.stderr
    assert output.index("CHANGELOG.md обновлён") < output.index("RMS checked")
    assert output.index("RMS checked") < output.index("Graphify checked extract")
    assert git(repo, "status", "--porcelain").stdout == ""
    entry = git(repo, "show", "HEAD:CHANGELOG.md").stdout
    assert f"## Не выпущено\n\n- {note}" in entry
    assert "- Прежняя запись." in entry

    write(repo, CHANGED_FILE, "published = False\n")
    git(repo, "add", CHANGED_FILE)
    git(repo, "commit", "-qm", "same note")
    assert git(repo, "show", "HEAD:CHANGELOG.md").stdout == entry


def test_precommit_without_note_runs_checks_without_editing_changelog(hook_repo: Path) -> None:
    repo = hook_repo
    write(repo, CHANGED_FILE, "published = True\n")
    write(repo, "README.md", "[История изменений](CHANGELOG.md)\n")
    git(repo, "add", CHANGED_FILE, "README.md")
    result = git(repo, "commit", "-m", "no release note")

    assert "RMS checked" in result.stderr
    assert "Graphify checked extract" in result.stderr
    assert git(repo, "show", "HEAD:CHANGELOG.md").stdout == BASE_LOG
    assert (repo / "CHANGELOG.md").read_text(encoding="utf-8") == BASE_LOG
    assert git(repo, "status", "--porcelain").stdout == ""


def test_precommit_preserves_staged_and_unstaged_changelog(
    hook_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = hook_repo
    note = "Редактор видит адрес источника."
    monkeypatch.setenv("AELEV_MEDIA_CHANGELOG_ENTRY", note)
    unstaged = BASE_LOG + "\nЛокальные заметки.\n"
    write(repo, "CHANGELOG.md", unstaged)
    write(repo, CHANGED_FILE, "published = True\n")
    git(repo, "add", CHANGED_FILE)
    git(repo, "commit", "-qm", "custom")
    committed = git(repo, "show", "HEAD:CHANGELOG.md").stdout
    assert note in committed
    assert "Локальные заметки" not in committed
    assert (repo / "CHANGELOG.md").read_text(encoding="utf-8") == unstaged

    manual = committed + "- Запись редактора.\n"
    write(repo, "CHANGELOG.md", manual)
    git(repo, "add", "CHANGELOG.md")
    git(repo, "commit", "-qm", "manual")
    assert git(repo, "show", "HEAD:CHANGELOG.md").stdout == manual


def test_precommit_handles_path_commit_and_failed_retry(
    hook_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = hook_repo
    monkeypatch.setenv("AELEV_MEDIA_CHANGELOG_ENTRY", "Первая запись.")
    write(repo, CHANGED_FILE, "published = True\n")
    write(repo, "later.md", "Другая задача.\n")
    git(repo, "add", "later.md")
    git(repo, "commit", "-qm", "partial", "--only", CHANGED_FILE)
    committed = git(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD").stdout
    assert set(committed.splitlines()) == {"CHANGELOG.md", CHANGED_FILE}
    assert git(repo, "status", "--porcelain").stdout == "A  later.md\n"

    note = "Запись при повторе."
    monkeypatch.setenv("AELEV_MEDIA_CHANGELOG_ENTRY", note)
    monkeypatch.setenv("TEST_FAIL_RMS", "1")
    failure = git(repo, "commit", "-m", "will fail", check=False)
    assert failure.returncode != 0
    assert "Graphify checked" not in failure.stderr
    assert note not in git(repo, "show", "HEAD:CHANGELOG.md").stdout
    monkeypatch.delenv("TEST_FAIL_RMS")
    git(repo, "commit", "-qm", "retry")
    assert git(repo, "show", "HEAD:CHANGELOG.md").stdout.count(note) == 1
    assert git(repo, "status", "--porcelain").stdout == ""
