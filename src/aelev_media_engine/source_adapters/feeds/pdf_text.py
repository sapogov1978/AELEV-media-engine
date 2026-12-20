"""Извлечение текста PDF в отдельном процессе с ограничением ресурсов."""

import io
import sys


def main() -> None:
    if sys.platform.startswith("linux"):
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (256 << 20, 256 << 20))
        resource.setrlimit(resource.RLIMIT_CPU, (4, 4))
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(sys.stdin.buffer.read()))
    if reader.is_encrypted:
        return
    remaining = 100_000
    for page in reader.pages[:32]:
        text = " ".join(page.extract_text().split())[:remaining]
        if text:
            sys.stdout.buffer.write(text.encode("utf-8") + b"\n")
            remaining -= len(text) + 1
        if remaining <= 0:
            break


if __name__ == "__main__":
    main()
