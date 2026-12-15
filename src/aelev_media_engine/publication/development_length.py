"""Измерение оригинала новости до выбора конкретных каналов."""

from dataclasses import dataclass, replace
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.image_api import DraftImageView
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest
from aelev_media_engine.publication.models import Platform

# Только для локального измерения. Публикация получает настоящее вложение из черновика.
_ZERO = UUID(int=0)
_PHOTO = DraftImageView(id=_ZERO, media_type="image/jpeg", size=1, sha256="0" * 64, url="")


class CaptionLengthError(ValueError):
    """Число единиц в ответе автора вышло за границы подписи."""


@dataclass(frozen=True, slots=True)
class DevelopmentLength:
    maximum: int
    unit: str
    reserve: int
    adapter_key: str

    @property
    def minimum(self) -> int:
        return (self.maximum + 1) // 2

    @property
    def available(self) -> int:
        return self.maximum - self.reserve

    def check(self, language: Language, url: str, title: str, text: str) -> None:
        from aelev_media_engine.publication.variants import variant_formatters

        render = variant_formatters({self.adapter_key})[self.adapter_key]
        request = _photo_post(language, url, title, text)
        full = render(request)
        # Не засчитываем ссылку, метку и разметку заголовка в авторский минимум.
        prose = render(
            replace(
                request, title=None, text=f"{title}\n\n{text}", source_url=None, editorial_tag=None
            )
        )
        if prose.used < self.minimum or full.used > full.maximum:
            raise CaptionLengthError(
                f"Длина текста новости выходит за пределы подписи к фото. "
                f"Получено {prose.used} ({self.unit}). Нужно от {self.minimum} до {self.available}."
            )


def _photo_post(language: Language, url: str, title: str, text: str) -> AutomaticDeliveryRequest:
    from aelev_media_engine.publication.development_queue import DEFAULT_DEVELOPMENT_TAG

    return AutomaticDeliveryRequest(
        attempt_id=_ZERO,
        route_id=_ZERO,
        destination_id=_ZERO,
        destination_url="",
        credential_ref="",
        language=language,
        image=_PHOTO,
        source_url=url,
        editorial_tag=DEFAULT_DEVELOPMENT_TAG,
        title=title,
        text=text,
    )


def development_length(keys: set[str], language: Language, url: str) -> DevelopmentLength | None:
    from aelev_media_engine.publication.variants import variant_formatters

    # Проба измеряет ссылку, метку и оформление тем же кодом, что и отправка.
    sample = _photo_post(language, url, "A", "B")
    candidates = []
    for key, render in variant_formatters(keys).items():
        try:
            post = render(sample)
        except ValueError:
            # Например, адаптер Reddit допускает только текст.
            continue
        reserve = post.used - len("A\n\nB")
        candidates.append(DevelopmentLength(post.maximum, post.unit, reserve, key))
    return max(
        candidates, key=lambda item: (item.maximum, item.available, item.adapter_key), default=None
    )


async def current_development_length(
    session: AsyncSession, language: Language, url: str
) -> DevelopmentLength | None:
    keys = await session.scalars(
        select(Platform.adapter_key)
        .where(Platform.enabled, Platform.deleted_at.is_(None), Platform.adapter_key.is_not(None))
        .distinct()
    )
    return development_length({key for key in keys if key}, language, url)
