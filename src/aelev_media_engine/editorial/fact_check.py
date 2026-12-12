import asyncio
import re
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from typing import Annotated, Literal, Protocol, runtime_checkable
from unicodedata import normalize
from uuid import UUID

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
)
from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.editorial.citations import citation_end
from aelev_media_engine.editorial.evidence_origin import is_origin_url
from aelev_media_engine.editorial.fact_check_jobs import (
    FACT_CHECK_KIND,
    FactCheckJob,
    enqueue_fact_check,
    fact_check_on_request,
    parse_fact_check_job,
)
from aelev_media_engine.editorial.forward_model_policy import (
    ForwardSourcePolicy,
    draft_forwarded_source_policy,
    linked_article_source_policy,
)
from aelev_media_engine.editorial.material_probe import (
    TelegramMaterialUnavailable,
    read_forwarded_telegram_material,
)
from aelev_media_engine.editorial.model_admission import record_model_admission
from aelev_media_engine.editorial.models import Draft, Language, MaterialKind
from aelev_media_engine.editorial.review import _VERDICT_PRIORITY, record_fact_check
from aelev_media_engine.editorial.review_models import (
    CheckVerdict,
    FactCheckEvidence,
    FactCheckFinding,
    FactCheckReport,
)
from aelev_media_engine.editorial.service import (
    DraftConflict,
    DraftNotFound,
    _checked_text,
    _current_revision,
    ensure_draft_review_available,
    external_expires_at,
)
from aelev_media_engine.editorial_bot.models import ForwardedPost
from aelev_media_engine.job_models import Job, JobState
from aelev_media_engine.jobs import Lease, lock_current_lease, utc_now
from aelev_media_engine.security.access import Action, Principal, authorize, record_audit
from aelev_media_engine.source_adapters.contracts import SourceAdapterError, https_url
from aelev_media_engine.sources.editorial import get_editorial_source_for_model
from aelev_media_engine.sources.models import Source
from aelev_media_engine.sources.schemas import WebURL
from aelev_media_engine.sources.service import (
    SourceConflict,
    SourceNotFound,
    SourcePermissionDenied,
)
from aelev_media_engine.worker import Handler, LostLease, PreparedHandler, RetryJob

_PROVIDER_TIMEOUT_SECONDS = 20.0
_EVIDENCE_ADMISSION = "fact_check.evidence_admitted"
_MODEL_ADMISSION = "fact_check.model_admitted"


def _official_url(value: str) -> str:
    try:
        https_url(value)
    except SourceAdapterError:
        raise ValueError("Допускается HTTPS-ссылка на публичное доказательство") from None
    return value


class _ProviderData(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        hide_input_in_errors=True,
        revalidate_instances="always",
    )


class PrimaryReport(_ProviderData):
    url: Annotated[WebURL, AfterValidator(_official_url)]
    registered: bool


class FactCheckRequest(_ProviderData):
    language: Language
    title: str | None = Field(default=None, repr=False)
    text: str = Field(repr=False)
    schema_version: Literal[2] = 2
    prompt_version: Literal["v2"] = "v2"
    primary_report: PrimaryReport | None = Field(default=None, exclude=True, repr=False)
    origin_urls: tuple[str, ...] = Field(default=(), exclude=True, repr=False)


def _evidence_text(value: str) -> str:
    return _checked_text(value, 8_000, "Некорректный фрагмент доказательства")


class OfficialEvidence(_ProviderData):
    url: Annotated[WebURL, AfterValidator(_official_url)]
    acquired_at: AwareDatetime
    excerpt: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1, max_length=8_000),
        AfterValidator(_evidence_text),
    ] = Field(repr=False)
    canonical_url: Annotated[WebURL, AfterValidator(_official_url)] | None = None


def _evidence_excerpt_key(excerpt: str) -> str:
    return " ".join(re.findall(r"\w+", normalize("NFKC", excerpt).casefold()))


def independent_evidence(
    evidence: tuple[OfficialEvidence, ...], origin_urls: tuple[str, ...]
) -> tuple[OfficialEvidence, ...]:
    origin_documents = tuple(item for item in evidence if is_origin_url(item.url, origin_urls))
    source_urls = origin_urls + tuple(
        item.canonical_url for item in origin_documents if item.canonical_url is not None
    )
    origin_excerpts = {
        key
        for item in evidence
        if any(
            is_origin_url(url, source_urls)
            for url in (item.url, item.canonical_url)
            if url is not None
        )
        if (key := _evidence_excerpt_key(item.excerpt))
    }
    return tuple(
        item
        for item in evidence
        if not is_origin_url(item.url, source_urls)
        and (item.canonical_url is None or not is_origin_url(item.canonical_url, source_urls))
        and _evidence_excerpt_key(item.excerpt) not in origin_excerpts
    )


class Finding(_ProviderData):
    assertion: Annotated[str, StringConstraints(min_length=1, max_length=2_000)] = Field(repr=False)
    verdict: CheckVerdict
    note: Annotated[str, StringConstraints(max_length=2_000)] = Field(repr=False)
    evidence_urls: Annotated[tuple[str, ...], Field(max_length=10)]
    citation_excerpt: Annotated[str, StringConstraints(min_length=1, max_length=2_000)] | None = (
        Field(repr=False)
    )


class FactCheckResult(_ProviderData):
    language: Language
    verdict: CheckVerdict
    findings: Annotated[tuple[Finding, ...], Field(max_length=100)]


class FactCheckProvider(Protocol):
    async def find_evidence(self, request: FactCheckRequest) -> tuple[OfficialEvidence, ...]:
        """Получить проверенные публичные документы от официальных источников."""
        ...

    async def check(
        self, request: FactCheckRequest, evidence: tuple[OfficialEvidence, ...]
    ) -> FactCheckResult: ...


@runtime_checkable
class PrimaryReportReader(Protocol):
    async def read_primary_report(self, report: PrimaryReport) -> OfficialEvidence | None: ...


class FactCheckProviderError(RuntimeError):
    """Ошибка провайдера с безопасным сообщением для очереди."""


@dataclass(frozen=True, slots=True)
class _ForwardedArticle:
    source_url: str
    published_at: datetime
    report: PrimaryReport


@dataclass(frozen=True, slots=True)
class _CheckInput:
    request: FactCheckRequest
    source_policy: ForwardSourcePolicy
    expires_at: datetime | None
    forwarded_article: _ForwardedArticle | None

    def remaining_time(self, lease: Lease) -> float:
        now = utc_now()
        lease_seconds = (lease.expires_at - now).total_seconds()
        if lease_seconds <= 0:
            raise LostLease
        if self.expires_at is not None:
            lease_seconds = min(lease_seconds, (self.expires_at - now).total_seconds())
        return lease_seconds


type ManualFactCheckStatus = Literal["queued", "completed"]


async def request_manual_fact_check(
    session: AsyncSession, principal: Principal, draft_id: UUID
) -> ManualFactCheckStatus:
    authorize(principal, Action.APPROVE_PUBLICATION)
    draft = await session.get(Draft, draft_id)
    if draft is None or draft.deleted_at is not None:
        raise DraftNotFound("Черновик не найден")
    source_revision_id = draft.source_revision_id
    if not fact_check_on_request(draft):
        raise DraftConflict("Ручной запуск доступен для новостей разработки и собственных постов")
    if draft.kind is MaterialKind.DEVELOPMENT:
        if source_revision_id is None:
            raise DraftConflict("У новости разработки нет записи ченджлога")
        try:
            await get_editorial_source_for_model(session, source_revision_id)
        except (SourceConflict, SourceNotFound, SourcePermissionDenied):
            raise DraftConflict(
                "Для этой записи ченджлога требуется действующий допуск к автоматической проверке"
            ) from None

    draft = await session.get(Draft, draft_id, with_for_update=True, populate_existing=True)
    if draft is None or draft.deleted_at is not None:
        raise DraftNotFound("Черновик не найден")
    if draft.source_revision_id != source_revision_id:
        raise DraftConflict("Источник черновика изменился. Откройте новость заново")
    if draft.archived_at is not None:
        raise DraftConflict("Пост находится в архиве")
    await ensure_draft_review_available(session, principal, draft_id)
    revision = await _current_revision(session, draft_id, draft.language)
    if revision is None:
        raise DraftConflict("Исходный текст отсутствует")
    if await session.scalar(select(exists().where(FactCheckReport.revision_id == revision.id))):
        return "completed"
    previous = await session.scalar(
        select(Job)
        .where(
            Job.kind == FACT_CHECK_KIND,
            Job.payload["revision_id"].as_string() == str(revision.id),
        )
        .order_by(Job.created_at.desc(), Job.id.desc())
        .limit(1)
    )
    if previous is not None and previous.state in {JobState.QUEUED, JobState.RUNNING}:
        return "queued"
    created = await enqueue_fact_check(
        session, draft, revision, manual=True, retry_of=previous.id if previous else None
    )
    if created is not None and created.created:
        record_audit(
            session,
            actor_id=principal.actor_id,
            subject_id=revision.id,
            action="fact_check.requested",
            now=utc_now(),
        )
    return "queued"


async def _input(
    session: AsyncSession, job: FactCheckJob, *, lock: bool = False
) -> _CheckInput | None:
    reference = (
        await session.execute(
            select(
                Draft.source_revision_id, Draft.request_id, Draft.source_url, Draft.article_url
            ).where(Draft.id == job.draft_id)
        )
    ).one_or_none()
    if reference is None:
        return None

    source_revision_id, request_id, source_url, article_url = reference
    access = None
    registered_url = None
    forwarded_article = None
    if source_revision_id is None:
        policy = await draft_forwarded_source_policy(
            session, request_id=request_id, source_url=source_url
        )
        if policy is None:
            return None
        if source_url is not None and article_url is not None:
            post = await session.get(ForwardedPost, request_id)
            if post is not None and post.url == source_url:
                article_policy = await linked_article_source_policy(session, article_url)
                if article_policy is None:
                    return None
                policy += article_policy
                forwarded_article = _ForwardedArticle(
                    source_url,
                    post.published_at,
                    PrimaryReport(url=article_url, registered=bool(article_policy)),
                )
    else:
        # Связанные операции блокируют источник и учётную запись перед черновиком.
        try:
            access = await get_editorial_source_for_model(
                session, source_revision_id, draft_id=job.draft_id
            )
        except (SourceConflict, SourceNotFound, SourcePermissionDenied):
            return None
        policy = ((access.source.id, access.policy_version),)
        registered_url = await session.scalar(
            select(Source.url).where(Source.id == access.source.id)
        )

    draft = await session.get(
        Draft, job.draft_id, with_for_update={"read": not lock}, populate_existing=True
    )
    if (
        draft is None
        or draft.deleted_at is not None
        or draft.archived_at is not None
        or draft.source_revision_id != source_revision_id
        or draft.request_id != request_id
        or draft.source_url != source_url
        or draft.article_url != article_url
        or fact_check_on_request(draft) != job.manual
        or (access is not None and access.source.kind.value != draft.kind.value)
    ):
        return None
    from aelev_media_engine.publication.freshness import draft_requeue_time

    returned_at = (
        await draft_requeue_time(session, draft.id) if draft.kind is MaterialKind.EXTERNAL else None
    )
    deadlines = [external_expires_at(draft.kind, draft.published_at, requeued_at=returned_at)]
    if access is not None:
        deadlines.extend((access.source.expires_at, access.credential_expires_at))
    expires_at = min((deadline for deadline in deadlines if deadline is not None), default=None)
    if expires_at is not None and expires_at <= utc_now():
        return None

    revision = await _current_revision(session, draft.id, job.language)
    if revision is None or revision.id != job.revision_id:
        return None
    if revision.original_revision_id is not None:
        original = await _current_revision(session, draft.id, draft.language)
        if original is None or original.id != revision.original_revision_id:
            return None
    existing = await session.scalar(
        select(exists().where(FactCheckReport.revision_id == revision.id))
    )
    if existing:
        return None
    observed_url = access.source.url if access is not None else None
    origin_urls = tuple(
        dict.fromkeys(url for url in (source_url, article_url, observed_url, registered_url) if url)
    )
    return _CheckInput(
        request=FactCheckRequest(
            language=revision.language,
            title=revision.title,
            text=revision.text,
            origin_urls=origin_urls,
        ),
        source_policy=policy,
        expires_at=expires_at,
        forwarded_article=forwarded_article,
    )


def _same_input(current: _CheckInput | None, expected: _CheckInput) -> bool:
    if current is None:
        return False
    if current != expected:
        raise RetryJob(utc_now())
    return True


def _evidence_for_report(
    result: FactCheckResult, evidence: tuple[OfficialEvidence, ...], request: FactCheckRequest
) -> tuple[CheckVerdict, list[FactCheckFinding], list[FactCheckEvidence]]:
    retrieved_urls = {item.url for item in evidence}
    references = {url for finding in result.findings for url in finding.evidence_urls}
    if not references <= retrieved_urls:
        raise FactCheckProviderError("Проверка сослалась на отсутствующее доказательство")

    origin_urls = request.origin_urls
    if request.primary_report is not None:
        origin_urls += (request.primary_report.url,)
    corroboration = independent_evidence(evidence, origin_urls)
    independent_urls = {item.url for item in corroboration}
    findings: list[FactCheckFinding] = []
    for finding in result.findings:
        evidence_urls = list(
            dict.fromkeys(url for url in finding.evidence_urls if url in independent_urls)
        )
        unsupported = not evidence_urls and finding.verdict is not CheckVerdict.WARNING
        item = FactCheckFinding(
            assertion=finding.assertion,
            verdict=CheckVerdict.WARNING if unsupported else finding.verdict,
            note=(
                "Проверка не нашла независимый официальный источник для этого утверждения."
                if not evidence_urls and (unsupported or finding.evidence_urls)
                else finding.note
            ),
            evidence_urls=evidence_urls,
        )
        excerpt = finding.citation_excerpt
        if (
            item["verdict"] is CheckVerdict.PASSED
            and excerpt is not None
            and citation_end(request.text, excerpt) is not None
        ):
            item["citation_excerpt"] = excerpt
        findings.append(item)
    verdict = max(
        (finding["verdict"] for finding in findings),
        key=_VERDICT_PRIORITY.__getitem__,
        default=CheckVerdict.WARNING,
    )
    if verdict is CheckVerdict.PASSED and result.verdict is not CheckVerdict.PASSED:
        verdict = CheckVerdict.WARNING
    snapshots = [
        FactCheckEvidence(
            url=item.url,
            acquired_at=item.acquired_at.isoformat(),
            sha256=sha256(item.excerpt.encode()).hexdigest(),
        )
        for item in corroboration
        if item.url in references
    ]
    return verdict, findings, snapshots


async def _skip(_session: AsyncSession, _lease: Lease) -> None:
    pass


async def _with_verified_report(
    request: FactCheckRequest, article: _ForwardedArticle
) -> FactCheckRequest:
    try:
        post = await read_forwarded_telegram_material(article.source_url, article.published_at)
    except TelegramMaterialUnavailable:
        return request
    if post is None or post.primary_article_url != article.report.url:
        return request
    return request.model_copy(update={"primary_report": article.report})


def build_fact_check_handler(provider: FactCheckProvider) -> PreparedHandler:
    async def prepare(sessions: async_sessionmaker[AsyncSession], lease: Lease) -> Handler:
        job = parse_fact_check_job(lease)
        async with sessions.begin() as session:
            candidate = await _input(session, job)
            if candidate is None:
                return _skip
            if candidate.forwarded_article is None and not await record_model_admission(
                session, lease, action=_EVIDENCE_ADMISSION, expires_at=candidate.expires_at
            ):
                return _skip

        try:
            request = candidate.request
            primary_evidence = None
            if candidate.forwarded_article is not None:
                request = await _with_verified_report(request, candidate.forwarded_article)
                report = request.primary_report
                if report is not None and isinstance(provider, PrimaryReportReader):
                    primary_evidence = await provider.read_primary_report(report)
                    if primary_evidence is not None:
                        primary_evidence = OfficialEvidence.model_validate(primary_evidence)
                        if primary_evidence.url != report.url:
                            raise FactCheckProviderError("Адрес отчёта отличается от оригинала")
                if primary_evidence is None:
                    request = candidate.request
                async with sessions.begin() as session:
                    if not _same_input(await _input(session, job), candidate):
                        return _skip
                    if not await record_model_admission(
                        session, lease, action=_EVIDENCE_ADMISSION, expires_at=candidate.expires_at
                    ):
                        return _skip
            timeout = candidate.remaining_time(lease)
            if timeout <= 0:
                return _skip
            async with asyncio.timeout(min(timeout, _PROVIDER_TIMEOUT_SECONDS)):
                candidates = await provider.find_evidence(request)
            if not isinstance(candidates, tuple) or len(candidates) > 20:
                raise FactCheckProviderError("Получен недопустимый набор доказательств")
            evidence = tuple(OfficialEvidence.model_validate(item) for item in candidates)
            if primary_evidence is not None:
                evidence = (
                    primary_evidence,
                    *(item for item in evidence if item.url != primary_evidence.url),
                )
            if len({item.url for item in evidence}) != len(evidence) or any(
                item.acquired_at > utc_now() for item in evidence
            ):
                raise FactCheckProviderError("Неоднозначный снимок доказательств")

            async with sessions.begin() as session:
                if not _same_input(await _input(session, job), candidate):
                    return _skip
                if not await record_model_admission(
                    session, lease, action=_MODEL_ADMISSION, expires_at=candidate.expires_at
                ):
                    return _skip
            timeout = candidate.remaining_time(lease)
            if timeout <= 0:
                return _skip
            async with asyncio.timeout(min(timeout, _PROVIDER_TIMEOUT_SECONDS)):
                raw = await provider.check(request, evidence)
            result = FactCheckResult.model_validate(raw)
            if result.language != request.language:
                raise FactCheckProviderError("Проверку вернули для другого языка")
            verdict, findings, snapshots = _evidence_for_report(result, evidence, request)
        except (LostLease, RetryJob, FactCheckProviderError):
            raise
        except (ValidationError, UnicodeError):
            raise FactCheckProviderError("Фактчекер вернул некорректные данные") from None
        except Exception:
            raise FactCheckProviderError("Поставщик фактчекинга недоступен") from None

        async def apply(session: AsyncSession, lease: Lease) -> None:
            if not _same_input(await _input(session, job, lock=True), candidate):
                return
            if not await lock_current_lease(session, lease, now=utc_now()):
                raise LostLease
            if candidate.remaining_time(lease) <= 0:
                return
            await record_fact_check(
                session,
                draft_id=job.draft_id,
                revision_id=job.revision_id,
                verdict=verdict,
                findings=findings,
                evidence=snapshots,
            )

        return apply

    return PreparedHandler(prepare)
