from aelev_media_engine.editorial.models import Draft, Language, MaterialKind, MaterialLanguage

_MATERIAL_AUDIENCES = {
    MaterialLanguage.EN: tuple(Language),
    MaterialLanguage.RU: (Language.RU,),
    MaterialLanguage.SR: (Language.SR_LATN,),
}


def material_audiences(language: MaterialLanguage | None) -> tuple[Language, ...]:
    return _MATERIAL_AUDIENCES[language] if language is not None else ()


def release_languages(draft: Draft) -> tuple[Language, ...]:
    if draft.kind is not MaterialKind.EXTERNAL:
        return tuple(Language)
    allowed = material_audiences(draft.material_language)
    if draft.release_languages is None:
        return allowed
    return tuple(language for language in allowed if language.value in draft.release_languages)
