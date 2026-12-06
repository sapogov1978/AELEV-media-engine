from aelev_media_engine.editorial.evidence_origin import is_origin_url
from aelev_media_engine.editorial.review_models import CheckVerdict, FactCheckReport


def citation_end(text: str, excerpt: str) -> int | None:
    start = text.find(excerpt)
    if not excerpt.strip() or start < 0 or text.find(excerpt, start + 1) >= 0:
        return None
    end = start + len(excerpt)
    if (start > 0 and text[start - 1].isalnum() and excerpt[0].isalnum()) or (
        end < len(text) and text[end].isalnum() and excerpt[-1].isalnum()
    ):
        return None
    return end


def publication_text_with_citations(
    text: str, report: FactCheckReport | None, *, origin_urls: tuple[str, ...] = ()
) -> str:
    if report is None or not report.evidence:
        return text
    verified_urls = {
        item["url"] for item in report.evidence if not is_origin_url(item["url"], origin_urls)
    }
    citations: list[tuple[int, str]] = []
    for finding in report.findings:
        excerpt = finding.get("citation_excerpt")
        if finding["verdict"] != CheckVerdict.PASSED or excerpt is None:
            continue
        end = citation_end(text, excerpt)
        url = next(
            (
                url
                for url in finding["evidence_urls"]
                if url in verified_urls and url.startswith("https://")
            ),
            None,
        )
        if end is not None and url is not None:
            citations.append((end, url))

    parts: list[str] = []
    used: set[str] = set()
    start = 0
    for end, url in sorted(citations):
        if url not in used and url not in text:
            parts.extend((text[start:end], f" ({url})"))
            used.add(url)
            start = end
    parts.append(text[start:])
    return "".join(parts)
