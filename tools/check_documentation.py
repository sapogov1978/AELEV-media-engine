#!/usr/bin/env python3

"""Проверка внутренних ссылок Markdown по содержимому индекса Git."""

import io
import posixpath
import re
import subprocess
from urllib.parse import unquote, urlsplit

DOCUMENT_LINK = re.compile(r"!?\[[^\]\n]+\]\((<[^>\n]+>|[^\s)]+)(?:\s+\"[^\n]*\")?\)")
CODE_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


def unresolved_links(path, content, tracked_paths, tracked_directories):
    active_fence = None
    for number, line in enumerate(content.splitlines(), start=1):
        fence = CODE_FENCE.match(line)
        if fence:
            marker = fence.group(1)
            if active_fence is None:
                active_fence = marker
            elif marker.startswith(active_fence) and line[fence.end() :].strip() == "":
                active_fence = None
            continue
        if active_fence is not None:
            continue

        for match in DOCUMENT_LINK.finditer(line):
            link = urlsplit(match.group(1).strip("<>"))
            if link.scheme or link.netloc or not link.path:
                continue
            target = unquote(link.path)
            if target.startswith("/"):
                resolved = posixpath.normpath(target.lstrip("/"))
            else:
                resolved = posixpath.normpath(posixpath.join(posixpath.dirname(path), target))
            if resolved not in tracked_paths and resolved not in tracked_directories:
                yield f"{path}:{number}: ссылка ведёт на отсутствующий в индексе путь {target}"


def main():
    entries = subprocess.check_output(["git", "ls-files", "--stage", "-z"])
    tracked_paths = {}
    for entry in entries.split(b"\0"):
        if entry:
            metadata, path = entry.split(b"\t", 1)
            tracked_paths[path.decode()] = metadata.split()[1]
    tracked_directories = {"."}
    for path in tracked_paths:
        directory = posixpath.dirname(path)
        while directory and directory not in tracked_directories:
            tracked_directories.add(directory)
            directory = posixpath.dirname(directory)

    documents = sorted(path for path in tracked_paths if path.endswith(".md"))
    requests = b"".join(tracked_paths[path] + b"\n" for path in documents)
    blobs = io.BytesIO(subprocess.check_output(["git", "cat-file", "--batch"], input=requests))
    errors = []
    for path in documents:
        _, kind, size = blobs.readline().split()
        if kind != b"blob":
            raise ValueError(f"В индексе Git вместо документа найден другой объект: {path}")
        content = blobs.read(int(size)).decode("utf-8")
        blobs.read(1)  # Git завершает тело каждого объекта переводом строки.
        errors.extend(unresolved_links(path, content, tracked_paths, tracked_directories))

    if errors:
        print("\n".join(errors))
        return 1

    print(f"Проверены внутренние ссылки в документах из индекса Git: {len(documents)}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
