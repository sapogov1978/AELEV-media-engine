#!/usr/bin/env python3

"""Добавить запись о подготовленных изменениях в индекс Git."""

import json
import os
import subprocess
import sys
from pathlib import Path

CHANGELOG = "CHANGELOG.md"
UNRELEASED = "## Не выпущено"
NOTE_ENV = "AELEV_MEDIA_CHANGELOG_ENTRY"
STATE_NAME = "aelev-changelog-before-commit.json"
AREAS = (
    ("src/aelev_media_engine/sources/", "реестр источников"),
    ("src/aelev_media_engine/source_", "сбор материалов"),
    ("src/aelev_media_engine/security/", "авторизация и безопасность"),
    ("src/", "приложение"),
    ("migrations/", "миграции PostgreSQL"),
    ("tests/", "тесты"),
    ((".githooks/", "tools/"), "инструменты разработки"),
    (("docs/", "README.md", "SPEC.md", "INDEX.md", "AGENTS.md", "GOALS.md"), "документация"),
)


def git(*args: str, data: bytes | None = None) -> bytes:
    return subprocess.check_output(["git", *args], input=data)


def staged_paths() -> list[str]:
    return [
        os.fsdecode(path)
        for path in git("diff", "--cached", "--name-only", "-z", "--no-renames").split(b"\0")
        if path
    ]


def note_for(paths: list[str]) -> str:
    supplied = os.environ.get(NOTE_ENV, "").strip().removeprefix("- ").strip()
    if supplied:
        if len(supplied.splitlines()) != 1:
            raise ValueError(f"{NOTE_ENV} должен содержать одну строку.")
        return supplied
    areas = dict.fromkeys(
        next(
            (area for prefix, area in AREAS if path.startswith(prefix)),
            "конфигурация репозитория",
        )
        for path in paths
    )
    return "Технические изменения (" + ", ".join(areas) + ")."


def add_note(original: bytes, note: str) -> bytes:
    text = original.decode("utf-8")
    lines = text.splitlines(keepends=True)
    header = next((i for i, line in enumerate(lines) if line.rstrip() == UNRELEASED), None)
    if header is None:
        heading = next((i for i, line in enumerate(lines) if line.startswith("## ")), len(lines))
        before = "".join(lines[:heading]).rstrip()
        after = "".join(lines[heading:])
        suffix = f"\n{after}" if after else ""
        return f"{before}\n\n{UNRELEASED}\n\n- {note}\n{suffix}".encode()
    position = header + 1
    while position < len(lines) and not lines[position].strip():
        position += 1
    following = lines[position] if position < len(lines) else ""
    separator = "\n" if following and not following.startswith("- ") else ""
    lines[header + 1 : position] = [f"\n- {note}\n{separator}"]
    return "".join(lines).encode()


def indexed_file() -> tuple[str, str] | None:
    entries = git("ls-files", "--stage", "--", CHANGELOG).splitlines()
    if len(entries) != 1:
        return None
    mode, blob, stage, _ = entries[0].decode().split(maxsplit=3)
    if stage != "0" or mode not in {"100644", "100755"}:
        return None
    return mode, blob


def state_path() -> Path:
    return Path(os.fsdecode(git("rev-parse", "--git-path", STATE_NAME).rstrip(b"\n")))


def update() -> None:
    paths = staged_paths()
    if not paths:
        return
    if CHANGELOG in paths:
        print("[pre-commit] Используется подготовленная запись CHANGELOG.md.")
        return

    entry = indexed_file()
    if entry is None:
        raise ValueError("CHANGELOG.md должен быть обычным файлом в индексе.")
    mode, before = entry
    original = git("cat-file", "blob", before)
    updated = add_note(original, note_for(paths))
    after = git("hash-object", "-w", "--stdin", data=updated).decode().strip()
    git("update-index", "--cacheinfo", mode, after, CHANGELOG)
    state_path().write_text(json.dumps({"before": before, "after": after}), encoding="utf-8")

    working_file = Path(CHANGELOG)
    if not working_file.is_symlink() and working_file.is_file():
        if working_file.read_bytes() == original:
            working_file.write_bytes(updated)
        else:
            print(
                "[pre-commit] Локальные правки CHANGELOG.md сохранены. Запись добавлена в индекс."
            )
            return
    print("[pre-commit] CHANGELOG.md обновлён в индексе.")


def sync_after_commit() -> None:
    path = state_path()
    if not path.exists():
        return
    state = json.loads(path.read_text(encoding="utf-8"))
    path.unlink()
    entry = indexed_file()
    if entry is not None and entry[1] == state["before"]:
        mode, _ = entry
        committed = git("rev-parse", f"HEAD:{CHANGELOG}").decode().strip()
        if committed == state["after"]:
            # При git commit --only pre-commit меняет временный индекс коммита.
            git("update-index", "--cacheinfo", mode, committed, CHANGELOG)


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["--after-commit"]:
            sync_after_commit()
        else:
            update()
    except (OSError, subprocess.CalledProcessError, ValueError) as error:
        sys.exit(f"Не удалось обработать CHANGELOG.md. {error}")
