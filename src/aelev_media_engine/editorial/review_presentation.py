from dataclasses import dataclass

from aelev_media_engine.editorial.evidence_origin import is_origin_url
from aelev_media_engine.editorial.models import Draft
from aelev_media_engine.editorial.review_models import (
    CheckVerdict,
    FactCheckFinding,
    FactCheckReport,
)
from aelev_media_engine.source_adapters.contracts import SourceAdapterError, https_url


@dataclass(frozen=True, slots=True)
class FactCheckPresentation:
    verdict: CheckVerdict
    findings: list[FactCheckFinding]


def present_fact_check(draft: Draft, report: FactCheckReport) -> FactCheckPresentation:
    origins = tuple(url for url in (draft.source_url, draft.article_url) if url)
    confirmed_urls = set()
    for snapshot in report.evidence:
        try:
            url = https_url(snapshot["url"])
        except SourceAdapterError:
            continue
        if not is_origin_url(url, origins):
            confirmed_urls.add(url)

    findings = []
    downgraded = set()
    for finding in report.findings:
        original_verdict = CheckVerdict(finding["verdict"])
        original_urls = finding["evidence_urls"]
        urls = list(dict.fromkeys(url for url in original_urls if url in confirmed_urls))
        unproven = not urls and original_verdict is not CheckVerdict.WARNING
        finding = finding.copy()
        finding["evidence_urls"] = urls
        if not urls:
            if unproven or original_urls:
                finding["note"] = (
                    "Проверка не нашла независимый официальный источник для этого утверждения."
                )
            finding.pop("citation_excerpt", None)
        if unproven:
            downgraded.add(original_verdict)
            finding["verdict"] = CheckVerdict.WARNING
        findings.append(finding)

    verdict = report.verdict
    if downgraded and (
        verdict is CheckVerdict.PASSED
        or (verdict in downgraded and all(finding["verdict"] != verdict for finding in findings))
    ):
        verdict = CheckVerdict.WARNING
    return FactCheckPresentation(verdict, findings)
