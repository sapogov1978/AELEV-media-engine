import json
import re
from dataclasses import dataclass
from urllib.parse import quote
from uuid import UUID

from pydantic import SecretStr

from aelev_media_engine.adapters.linkedin.transport import linkedin_request
from aelev_media_engine.security.credentials import CredentialScope
from aelev_media_engine.security.egress import ExternalRequestError

LINKEDIN_ADAPTER_KEY = "linkedin"
_ORGANIZATION_ID = re.compile(r"[1-9][0-9]{0,19}")
_COMPANY_URL = re.compile(
    r"https://(?:(?:www|[a-z]{2})\.)?linkedin\.com/company/"
    r"([a-z0-9](?:[a-z0-9-]{0,98}[a-z0-9])?)/?(?:\?[^#\s]*)?",
    re.IGNORECASE | re.ASCII,
)
_CAN_PUBLISH_PATH = (
    "/rest/organizationAuthorizations?bq=authorizationActionsAndImpersonator"
    "&authorizationActions=List((authorizationAction:(organizationContentAuthorizationAction:"
    "(actionType:ORGANIC_SHARE_CREATE))))"
)
_CONTENT_ACTION = frozenset(
    {
        "OrganizationContentAuthorizationAction",
        "OrganizationContentAuthorizationActionType",
        "organizationContentAuthorizationAction",
    }
)


def canonical_linkedin_organization_url(url: str) -> str | None:
    if len(url) > 2048 or any(
        char.isspace() or char == "\\" or ord(char) < 32 or ord(char) == 127 for char in url
    ):
        return None
    match = _COMPANY_URL.fullmatch(url)
    if match is None or (
        match[1].isascii() and match[1].isdecimal() and _ORGANIZATION_ID.fullmatch(match[1]) is None
    ):
        return None
    return f"https://www.linkedin.com/company/{match[1].lower()}"


@dataclass(frozen=True, slots=True)
class LinkedInAccount:
    credential_id: UUID
    organization_url: str
    organization_id: str

    def __post_init__(self) -> None:
        if canonical_linkedin_organization_url(self.organization_url) != self.organization_url:
            raise ValueError("Укажите адрес страницы организации в LinkedIn")
        if not isinstance(self.credential_id, UUID) or not valid_organization_id(
            self.organization_id
        ):
            raise ValueError("Некорректная привязка страницы LinkedIn")
        slug = self.organization_url.rsplit("/", 1)[-1]
        if slug.isdecimal() and slug != self.organization_id:
            raise ValueError("ID подключённой страницы LinkedIn отличается от адреса")

    @property
    def author(self) -> str:
        return f"urn:li:organization:{self.organization_id}"

    @property
    def scope(self) -> CredentialScope:
        return CredentialScope.for_hashed_account(
            LINKEDIN_ADAPTER_KEY, f"{self.author}/{self.organization_url}", "publish"
        )


def valid_organization_id(value: object) -> bool:
    return isinstance(value, str) and _ORGANIZATION_ID.fullmatch(value) is not None


async def _checked_get(path: str, token: SecretStr) -> dict[str, object]:
    try:
        response = await linkedin_request("GET", path, token)
    except ExternalRequestError as error:
        if error.code == "credential_unavailable":
            raise ValueError("Укажите действующий токен LinkedIn") from None
        raise
    if response.status_code in (401, 403):
        raise ValueError("Проверьте токен LinkedIn и право управлять этой страницей")
    if response.status_code == 404:
        raise ValueError("LinkedIn не нашёл эту страницу")
    if response.status_code != 200:
        raise ExternalRequestError("unsupported_response")
    try:
        payload = json.loads(response.body)
    except (ValueError, RecursionError):
        raise ExternalRequestError("unsupported_response") from None
    if not isinstance(payload, dict):
        raise ExternalRequestError("unsupported_response")
    return payload


def _returned_id(record: object) -> str | None:
    if not isinstance(record, dict):
        return None
    value = record.get("id")
    identifier = str(value) if type(value) is int else value
    return identifier if isinstance(identifier, str) and valid_organization_id(identifier) else None


async def _lookup_id(slug: str, token: SecretStr) -> str:
    if slug.isdecimal():
        result = (await _checked_get(f"/rest/organizationsLookup?ids=List({slug})", token)).get(
            "results"
        )
        if isinstance(result, dict) and _returned_id(result.get(slug)) == slug:
            return slug
    else:
        found = await _checked_get(f"/rest/organizations?q=vanityName&vanityName={slug}", token)
        result = found.get("elements")
        if isinstance(result, list):
            matches = [
                identifier
                for entry in result
                if isinstance(entry, dict)
                and isinstance(vanity := entry.get("vanityName"), str)
                and vanity.casefold() == slug
                and (identifier := _returned_id(entry)) is not None
            ]
            if len(matches) == 1:
                return matches[0]
    raise ValueError("LinkedIn не подтвердил адрес страницы")


def _matches_action(record: object, organization: str) -> bool:
    if not isinstance(record, dict) or record.get("organization") != organization:
        return False
    action = record.get("action")
    return (
        isinstance(action, dict)
        and len(action) == 1
        and any(
            key in _CONTENT_ACTION and value == {"actionType": "ORGANIC_SHARE_CREATE"}
            for key, value in action.items()
        )
    )


async def _can_publish(organization: str, token: SecretStr) -> bool:
    start = 0
    for _ in range(10):
        payload = await _checked_get(f"{_CAN_PUBLISH_PATH}&start={start}&count=100", token)
        groups = payload.get("elements")
        if not isinstance(groups, list) or len(groups) != 1 or not isinstance(groups[0], dict):
            raise ExternalRequestError("unsupported_response")
        group = groups[0]
        entries = group.get("elements")
        if not isinstance(entries, list):
            raise ExternalRequestError("unsupported_response")
        matches = [
            entry
            for entry in entries
            if isinstance(entry, dict) and _matches_action(entry, organization)
        ]
        if matches:
            return len(matches) == 1 and matches[0].get("status") == {
                "com.linkedin.organization.Approved": {}
            }
        paging = group.get("paging")
        links = paging.get("links") if isinstance(paging, dict) else None
        if not isinstance(links, list) or not any(
            isinstance(link, dict) and link.get("rel") == "next" for link in links
        ):
            break
        count = paging.get("count") if isinstance(paging, dict) else None
        if type(count) is not int or not 1 <= count <= 100:
            raise ExternalRequestError("unsupported_response")
        start += count
    return False


async def discover_linkedin_organization(url: str, token: SecretStr) -> str:
    address = canonical_linkedin_organization_url(url)
    if address is None:
        raise ValueError("Укажите адрес страницы организации в LinkedIn")
    identifier = await _lookup_id(address.rsplit("/", 1)[-1], token)
    organization = f"urn:li:organization:{identifier}"
    if not await _can_publish(organization, token):
        raise ValueError("LinkedIn не подтвердил право публиковать от имени этой организации")
    query = f"/rest/posts?author={quote(organization, safe='')}&q=author&count=1"
    result = await _checked_get(query, token)
    if not isinstance(result.get("elements"), list):
        raise ExternalRequestError("unsupported_response")
    return identifier
