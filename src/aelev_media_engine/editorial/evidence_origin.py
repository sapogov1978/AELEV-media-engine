from urllib.parse import urlsplit

_COUNTRY_DOMAIN_CATEGORIES = frozenset(
    {"ac", "co", "com", "edu", "gov", "mil", "net", "nom", "org", "sch"}
)
_TELEGRAM_HOSTS = frozenset({"t.me", "telegram.me", "telegram.org", "telegram.dog"})


def _publisher_domain(url: str) -> str | None:
    try:
        host = urlsplit(url).hostname
        if not host:
            return None
        host = host.rstrip(".").encode("idna").decode("ascii").lower()
    except (ValueError, UnicodeError):
        return None
    labels = host.split(".")
    if not labels[-1].isalpha():
        return host
    domain = ".".join(labels[-2:])
    if domain in _TELEGRAM_HOSTS:
        return "t.me"
    if len(labels) >= 3 and len(labels[-1]) == 2 and labels[-2] in _COUNTRY_DOMAIN_CATEGORIES:
        return ".".join(labels[-3:])
    return domain


def is_origin_url(url: str, origin_urls: tuple[str, ...]) -> bool:
    publisher = _publisher_domain(url)
    return publisher is not None and any(
        _publisher_domain(origin) == publisher for origin in origin_urls
    )
