import re
from dataclasses import dataclass
from urllib.parse import parse_qsl
from uuid import UUID

from pydantic import SecretStr

from aelev_media_engine.adapters.facebook.transport import FacebookGraphError, facebook_graph
from aelev_media_engine.security.credentials import CredentialScope
from aelev_media_engine.security.egress import ExternalRequestError

FACEBOOK_ADAPTER_KEY = "facebook"
_FACEBOOK_URL = re.compile(
    r"https://(?:(?:www|m)\.)?facebook\.com/([^/]+)/?", re.ASCII | re.IGNORECASE
)
_PAGE_ID = re.compile(r"[1-9][0-9]{0,29}")
_PAGE_USERNAME = re.compile(r"[a-z0-9](?:[a-z0-9.]{0,98}[a-z0-9])?")
_RESERVED = frozenset(
    {
        "events",
        "groups",
        "help",
        "home.php",
        "login",
        "login.php",
        "marketplace",
        "pages",
        "people",
        "photos",
        "reel",
        "search",
        "settings",
        "share",
        "share.php",
        "story.php",
        "watch",
    }
)
_TRACKING_PARAMS = frozenset({"mibextid", "ref", "refsrc", "locale"})


def canonical_facebook_page_url(url: str) -> str | None:
    if len(url) > 2048 or "#" in url or any(char.isspace() for char in url):
        return None
    address, _, query = url.partition("?")
    match = _FACEBOOK_URL.fullmatch(address)
    if match is None:
        return None
    path = match[1].lower()
    try:
        pairs = parse_qsl(query, strict_parsing=True, keep_blank_values=True, max_num_fields=6)
    except ValueError:
        return None
    allowed = _TRACKING_PARAMS | {"id"} if path == "profile.php" else _TRACKING_PARAMS
    if any(key not in allowed for key, _ in pairs):
        return None
    if path == "profile.php":
        identities = [value for key, value in pairs if key == "id"]
        if len(identities) == 1 and _PAGE_ID.fullmatch(identities[0]):
            return f"https://www.facebook.com/{identities[0]}"
        return None
    if _PAGE_USERNAME.fullmatch(path) is None or path in _RESERVED:
        return None
    if path.isdecimal() and _PAGE_ID.fullmatch(path) is None:
        return None
    return f"https://www.facebook.com/{path}"


@dataclass(frozen=True, slots=True)
class FacebookAccount:
    credential_id: UUID
    page_url: str
    page_id: str

    def __post_init__(self) -> None:
        if canonical_facebook_page_url(self.page_url) != self.page_url:
            raise ValueError("Укажите канонический адрес страницы Facebook из реестра")
        if not isinstance(self.credential_id, UUID) or _PAGE_ID.fullmatch(self.page_id) is None:
            raise ValueError("Некорректная привязка страницы Facebook")
        identity = self.page_url.rsplit("/", 1)[-1]
        if identity.isdecimal() and identity != self.page_id:
            raise ValueError("ID настроенной страницы Facebook отличается от ID токена")

    @property
    def scope(self) -> CredentialScope:
        return CredentialScope.for_hashed_account(
            FACEBOOK_ADAPTER_KEY, f"{self.page_id}/{self.page_url}", "publish"
        )


async def discover_facebook_page(url: str, token: SecretStr) -> str:
    address = canonical_facebook_page_url(url)
    if address is None:
        raise ValueError("Укажите HTTPS-адрес страницы Facebook")
    try:
        page = await facebook_graph(
            "GET", "/me", token, params={"fields": "id,category,link,username,can_post"}
        )
    except FacebookGraphError as error:
        if error.status_code == 429 or error.transient:
            raise ValueError(
                "Facebook временно ограничил проверку доступа. Повторите позже."
            ) from None
        raise ValueError("Проверьте токен страницы Facebook и права на чтение страницы.") from None
    except ExternalRequestError as error:
        if error.code == "credential_unavailable":
            raise ValueError("Вставьте действующий токен страницы Facebook.") from None
        raise ValueError("Не удалось проверить доступ к Facebook. Повторите позже.") from None

    category = page.get("category")
    page_id = page.get("id")
    if (
        not isinstance(category, str)
        or not category.strip()
        or not isinstance(page_id, str)
        or _PAGE_ID.fullmatch(page_id) is None
    ):
        raise ValueError("Вставьте токен страницы Facebook.")

    identity = address.rsplit("/", 1)[-1]
    if identity.isdecimal():
        matches = identity == page_id
    else:
        username, link = page.get("username"), page.get("link")
        matches = (isinstance(username, str) and username.lower() == identity) or (
            isinstance(link, str) and canonical_facebook_page_url(link) == address
        )
    if not matches:
        raise ValueError("Токен принадлежит другой странице Facebook.")
    if page.get("can_post") is False:
        raise ValueError("Facebook не разрешает публикацию с этим токеном страницы.")
    return page_id
