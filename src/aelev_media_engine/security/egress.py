import asyncio
import ipaddress
import json
import logging
import re
import socket
import ssl
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Iterable, Mapping
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from math import isfinite
from typing import Literal
from urllib.parse import quote, urljoin, urlsplit
from uuid import UUID, uuid4

import httpcore
from pydantic import SecretStr
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.security.credentials import (
    CredentialScope,
    CredentialUnavailable,
    CredentialVault,
)

type IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
type TelegramMethod = Literal["getChat", "getMe", "getChatMember", "sendMessage", "sendPhoto"]
type ViberSetupMethod = Literal["get_account_info", "set_webhook"]
type EgressErrorCode = Literal[
    "invalid_url",
    "blocked_address",
    "dns_failed",
    "blocked_origin",
    "peer_mismatch",
    "connect_failed",
    "invalid_headers",
    "credential_unavailable",
    "unsupported_response",
    "unsupported_encoding",
    "response_too_large",
    "invalid_redirect",
    "invalid_limits",
    "invalid_content_types",
    "invalid_publication_request",
    "credential_scope",
    "credential_origin",
    "too_many_redirects",
    "timeout",
    "network_failed",
]

_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_NATIVE_IPV6 = ipaddress.IPv6Network("2000::/3")
_REDIRECTS = frozenset({301, 302, 303, 307, 308})
_MAX_PUBLICATION_BYTES = 262_144
VIBER_CHANNEL_ORIGIN = "https://chatapi.viber.com"
_VIBER_TOKEN = re.compile(r"[A-Za-z0-9_+=/-]{20,512}")
TELEGRAM_BOT_ORIGIN = "https://api.telegram.org"
_TELEGRAM_SEND_METHODS = frozenset({"sendMessage", "sendPhoto"})
_TELEGRAM_METHODS = _TELEGRAM_SEND_METHODS | {"getChat", "getMe", "getChatMember"}
_MAX_TELEGRAM_PHOTO_BYTES = 5 * 1024 * 1024
_TELEGRAM_PHOTO_EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg"}
_TELEGRAM_TOKEN = re.compile(r"[1-9][0-9]{0,18}:[A-Za-z0-9_-]{20,128}")
_REQUEST_HEADERS = frozenset(
    {"accept", "if-none-match", "if-modified-since", "x-github-api-version"}
)
_RESPONSE_HEADERS = frozenset(
    {
        "content-type",
        "etag",
        "last-modified",
        "link",
        "retry-after",
        "ratelimit",
        "ratelimit-policy",
        "ratelimit-limit",
        "ratelimit-remaining",
        "ratelimit-reset",
        "x-ratelimit-limit",
        "x-ratelimit-remaining",
        "x-ratelimit-reset",
    }
)
_EXTERNAL_REQUEST = ContextVar("external_request", default=False)


class _TransportLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not _EXTERNAL_REQUEST.get()


# В DEBUG httpcore пишет заголовки ответа и исключения до нашей нормализации.
for _logger in ("httpcore.connection", "httpcore.http11"):
    logging.getLogger(_logger).addFilter(_TransportLogFilter())


class ExternalRequestError(RuntimeError):
    def __init__(self, code: EgressErrorCode) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class CredentialReference:
    id: UUID
    scope: CredentialScope
    origin: str = field(repr=False)
    revision: bytes | None = field(default=None, repr=False)


@dataclass(frozen=True)
class ExternalResponse:
    status_code: int
    content_type: str | None = field(repr=False)
    headers: Mapping[str, str] = field(repr=False)
    body: bytes = field(repr=False)
    url: str = field(repr=False)


@dataclass(frozen=True)
class _Endpoint:
    host: str
    port: int
    target: str

    @property
    def authority(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return host if self.port == 443 else f"{host}:{self.port}"

    @property
    def origin(self) -> str:
        return f"https://{self.authority}"

    @property
    def url(self) -> str:
        return self.origin + self.target


def _parse_endpoint(value: str, *, origin_only: bool = False) -> _Endpoint:
    if (
        len(value) > 8192
        or "\\" in value
        or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        raise ExternalRequestError("invalid_url")
    try:
        url = urlsplit(value)
        host = url.hostname
        if (
            url.scheme != "https"
            or not host
            or url.username is not None
            or "#" in value
            or (origin_only and (url.path not in ("", "/") or "?" in value))
        ):
            raise ValueError
        port = url.port if url.port is not None else 443
        if port == 0 or "%" in host:
            raise ValueError
        try:
            host = str(ipaddress.ip_address(host))
        except ValueError:
            host = host.encode("idna").decode("ascii").lower().removesuffix(".")
            if len(host) > 253 or any(not _DNS_LABEL.fullmatch(label) for label in host.split(".")):
                raise ValueError from None
        target = quote(url.path or "/", safe="/%:@!$&'()*+,;=")
        if url.query:
            target += "?" + quote(url.query, safe="/%?:@!$&'()*+,;=")
    except (ValueError, UnicodeError):
        raise ExternalRequestError("invalid_url") from None
    return _Endpoint(host, port, target)


def _public_address(value: str) -> IPAddress:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        raise ExternalRequestError("blocked_address") from None
    if (
        not address.is_global
        or address.is_multicast
        or address.is_reserved
        or (
            isinstance(address, ipaddress.IPv6Address)
            and (
                address not in _NATIVE_IPV6
                or address.scope_id is not None
                or address.sixtofour is not None
                or address.teredo is not None
            )
        )
    ):
        raise ExternalRequestError("blocked_address")
    return address


async def _resolve_hostname(host: str, port: int) -> tuple[str, ...]:
    results = await asyncio.get_running_loop().getaddrinfo(
        host + ".", port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP
    )
    return tuple(result[4][0] for result in results)


async def _addresses(endpoint: _Endpoint) -> tuple[IPAddress, ...]:
    try:
        ipaddress.ip_address(endpoint.host)
    except ValueError:
        pass
    else:
        return (_public_address(endpoint.host),)
    try:
        candidates = await _resolve_hostname(endpoint.host, endpoint.port)
    except OSError:
        raise ExternalRequestError("dns_failed") from None
    if not candidates:
        raise ExternalRequestError("dns_failed")
    # Запрещённый адрес делает недопустимым весь результат DNS.
    return tuple(dict.fromkeys(_public_address(value) for value in candidates))


class _PinnedBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, endpoint: _Endpoint, addresses: tuple[IPAddress, ...]) -> None:
        self._endpoint = endpoint
        self._addresses = addresses
        self._backend = httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        if host != self._endpoint.host or port != self._endpoint.port:
            raise ExternalRequestError("blocked_origin")
        for address in self._addresses:
            try:
                stream = await self._backend.connect_tcp(
                    str(address), port, timeout=timeout, socket_options=socket_options
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout):
                continue
            try:
                peer = stream.get_extra_info("server_addr")
                if not isinstance(peer, tuple) or len(peer) < 2 or peer[1] != port:
                    raise ExternalRequestError("peer_mismatch")
                if not isinstance(peer[0], str) or _public_address(peer[0]) != address:
                    raise ExternalRequestError("peer_mismatch")
            except ExternalRequestError:
                await stream.aclose()
                raise ExternalRequestError("peer_mismatch") from None
            return stream
        raise ExternalRequestError("connect_failed")


def _request_headers(
    supplied: Mapping[str, str] | None, content_types: frozenset[str]
) -> dict[str, str]:
    headers = {
        "accept": ", ".join(sorted(content_types)),
        "accept-encoding": "identity",
        "user-agent": "AELEVMediaEngine",
    }
    for name, value in (supplied or {}).items():
        name = name.lower()
        if name not in _REQUEST_HEADERS or not _valid_header(value):
            raise ExternalRequestError("invalid_headers")
        headers[name] = value
    return headers


def _valid_header(value: str) -> bool:
    return bool(value and len(value) <= 4096 and all(32 <= ord(char) < 127 for char in value))


async def _resolve_credential(
    operation: CredentialScope,
    credential_ref: CredentialReference,
    vault: CredentialVault | None,
    session: AsyncSession | None,
) -> SecretStr:
    if vault is None or session is None:
        raise ExternalRequestError("credential_unavailable")
    try:
        return (
            await vault.resolve(session, credential_ref.id, operation)
            if credential_ref.revision is None
            else await vault.resolve(
                session, credential_ref.id, operation, expected_revision=credential_ref.revision
            )
        )
    except (CredentialUnavailable, SQLAlchemyError):
        raise ExternalRequestError("credential_unavailable") from None


async def _authorization(
    operation: CredentialScope,
    credential_ref: CredentialReference,
    vault: CredentialVault | None,
    session: AsyncSession | None,
) -> str:
    secret = await _resolve_credential(operation, credential_ref, vault, session)
    token = secret.get_secret_value()
    if not _valid_header(token) or any(char.isspace() for char in token):
        raise ExternalRequestError("credential_unavailable")
    return f"Bearer {token}"


def _header_values(response: httpcore.Response, name: bytes) -> list[bytes]:
    return [value for key, value in response.headers if key.lower() == name]


def _response_headers(response: httpcore.Response) -> dict[str, str]:
    headers: dict[str, str] = {}
    for name, value in response.headers:
        key = name.decode("ascii").lower()
        if key in _RESPONSE_HEADERS:
            text = value.decode("latin-1")
            previous = headers.get(key)
            combined = f"{previous}, {text}" if previous is not None else text
            if _valid_header(combined):
                headers[key] = combined
    return headers


async def _read_response(
    response: httpcore.Response, endpoint: _Endpoint, types: frozenset[str], limit: int
) -> ExternalResponse:
    headers = _response_headers(response)
    media = _header_values(response, b"content-type")
    content_type = media[0].decode("latin-1").split(";", 1)[0].strip().lower() if media else None
    if response.status in (204, 304) or response.status >= 400:
        return ExternalResponse(response.status, content_type, headers, b"", endpoint.url)
    if not 200 <= response.status < 300 or len(media) != 1 or content_type not in types:
        raise ExternalRequestError("unsupported_response")
    encodings = _header_values(response, b"content-encoding")
    if encodings and [value.strip().lower() for value in encodings] != [b"identity"]:
        raise ExternalRequestError("unsupported_encoding")
    body = bytearray()
    async for chunk in response.aiter_stream():
        if len(body) + len(chunk) > limit:
            raise ExternalRequestError("response_too_large")
        body.extend(chunk)
    return ExternalResponse(response.status, content_type, headers, bytes(body), endpoint.url)


def _redirect(endpoint: _Endpoint, response: httpcore.Response) -> _Endpoint:
    locations = _header_values(response, b"location")
    if len(locations) != 1 or not locations[0]:
        raise ExternalRequestError("invalid_redirect")
    try:
        location = locations[0].decode("ascii")
        if not _valid_header(location) or "\\" in location or any(c.isspace() for c in location):
            raise ValueError
        return _parse_endpoint(urljoin(endpoint.url, location))
    except (ExternalRequestError, ValueError, UnicodeError):
        raise ExternalRequestError("invalid_redirect") from None


@asynccontextmanager
async def _pinned_exchange(
    endpoint: _Endpoint,
    addresses: tuple[IPAddress, ...],
    *,
    ssl_context: ssl.SSLContext,
    method: str,
    url: str,
    headers: Mapping[str, str],
    content: bytes | None,
    timeout_seconds: float,
) -> AsyncIterator[httpcore.Response]:
    async with (
        httpcore.AsyncConnectionPool(
            network_backend=_PinnedBackend(endpoint, addresses),
            ssl_context=ssl_context,
            max_connections=1,
            max_keepalive_connections=0,
        ) as client,
        client.stream(
            method,
            url,
            headers=list(headers.items()),
            content=content,
            extensions={"timeout": {"connect": min(3.0, timeout_seconds)}},
        ) as response,
    ):
        yield response


async def request_external(
    operation: CredentialScope,
    endpoint: str,
    credential_ref: CredentialReference | None = None,
    *,
    vault: CredentialVault | None = None,
    session: AsyncSession | None = None,
    credential_sessions: async_sessionmaker[AsyncSession] | None = None,
    allowed_origins: Collection[str] | None = None,
    allowed_content_types: Collection[str],
    headers: Mapping[str, str] | None = None,
    max_body_bytes: int = 1_048_576,
    timeout_seconds: float = 10.0,
    max_redirects: int = 3,
    before_request: Callable[[], Awaitable[None]] | None = None,
    publication_json: bytes | None = None,
    idempotency_key: UUID | None = None,
) -> ExternalResponse:
    """Выполнить запрос через проверяемое HTTPS-соединение.

    Адаптер задаёт допустимые типы тела и при необходимости список разрешённых origin.
    Ссылка на секрет должна поступать из проверенной конфигурации подключения.
    Ответы 204, 304 и ошибки HTTP передают метаданные с пустым телом.
    Допуск выполняется перед чтением секрета для каждого запроса и перенаправления.
    Отдельная фабрика сессий закрывает транзакцию секрета до обращения к сети.
    Для JSON-публикации нужны один разрешённый origin, учётные данные с действием publish,
    идентификатор операции и отключённые перенаправления.
    """
    if (
        max_body_bytes <= 0
        or max_redirects < 0
        or not isfinite(timeout_seconds)
        or timeout_seconds <= 0
    ):
        raise ExternalRequestError("invalid_limits")
    if credential_sessions is not None and session is not None:
        raise ExternalRequestError("credential_unavailable")
    types = frozenset(value.lower().strip() for value in allowed_content_types)
    if not types or any(not _valid_header(value) or "/" not in value for value in types):
        raise ExternalRequestError("invalid_content_types")
    origins = (
        {_parse_endpoint(value, origin_only=True).origin for value in allowed_origins}
        if allowed_origins is not None
        else None
    )
    credential_origin: str | None = None
    if credential_ref is not None:
        if credential_ref.scope != operation:
            raise ExternalRequestError("credential_scope")
        credential_origin = _parse_endpoint(credential_ref.origin, origin_only=True).origin
    current = _parse_endpoint(endpoint)
    request_headers = _request_headers(headers, types)
    method = "GET"
    if publication_json is not None:
        if (
            not isinstance(publication_json, bytes)
            or not 0 < len(publication_json) <= _MAX_PUBLICATION_BYTES
            or not isinstance(idempotency_key, UUID)
            or credential_origin is None
            or operation.operation != "publish"
            or origins != {credential_origin}
            or max_redirects != 0
        ):
            raise ExternalRequestError("invalid_publication_request")
        method = "POST"
        request_headers.update(
            {
                "content-type": "application/json",
                "content-length": str(len(publication_json)),
                "idempotency-key": str(idempotency_key),
            }
        )
    elif idempotency_key is not None:
        raise ExternalRequestError("invalid_publication_request")
    ssl_context = httpcore.default_ssl_context()
    log_context = _EXTERNAL_REQUEST.set(True)
    try:
        async with asyncio.timeout(timeout_seconds):
            for hop in range(max_redirects + 1):
                if origins is not None and current.origin not in origins:
                    raise ExternalRequestError("blocked_origin")
                if credential_origin is not None and current.origin != credential_origin:
                    raise ExternalRequestError("credential_origin")
                addresses = await _addresses(current)
                if before_request is not None:
                    await before_request()
                wire_headers = {**request_headers, "host": current.authority}
                if credential_ref is not None:
                    if credential_sessions is not None:
                        async with credential_sessions() as credential_session:
                            wire_headers["authorization"] = await _authorization(
                                operation, credential_ref, vault, credential_session
                            )
                    else:
                        wire_headers["authorization"] = await _authorization(
                            operation, credential_ref, vault, session
                        )
                async with _pinned_exchange(
                    current,
                    addresses,
                    ssl_context=ssl_context,
                    method=method,
                    url=current.url,
                    headers=wire_headers,
                    content=publication_json,
                    timeout_seconds=timeout_seconds,
                ) as response:
                    if response.status not in _REDIRECTS:
                        return await _read_response(response, current, types, max_body_bytes)
                    if hop == max_redirects:
                        raise ExternalRequestError("too_many_redirects")
                    current = _redirect(current, response)
    except (TimeoutError, httpcore.TimeoutException):
        raise ExternalRequestError("timeout") from None
    except (httpcore.NetworkError, httpcore.ProtocolError, OSError):
        raise ExternalRequestError("network_failed") from None
    finally:
        _EXTERNAL_REQUEST.reset(log_context)
    raise ExternalRequestError("too_many_redirects")


@dataclass(frozen=True, slots=True)
class TelegramPhoto:
    media_type: str
    content: bytes = field(repr=False)


def _telegram_photo_body(content: bytes, photo: TelegramPhoto) -> tuple[bytes, str]:
    try:
        params = json.loads(content)
    except ValueError:
        raise ExternalRequestError("invalid_publication_request") from None
    extension = _TELEGRAM_PHOTO_EXTENSIONS.get(photo.media_type)
    if (
        extension is None
        or not isinstance(photo.content, bytes)
        or not 0 < len(photo.content) <= _MAX_TELEGRAM_PHOTO_BYTES
        or not isinstance(params, dict)
        or params.keys() - {"chat_id", "caption", "caption_entities"}
        or type(params.get("chat_id")) is not int
        or params["chat_id"] >= 0
        or not isinstance(params.get("caption"), str)
    ):
        raise ExternalRequestError("invalid_publication_request")
    try:
        caption = params["caption"].encode("utf-8")
    except UnicodeEncodeError:
        raise ExternalRequestError("invalid_publication_request") from None
    fields = [("chat_id", str(params["chat_id"]).encode("ascii")), ("caption", caption)]
    if "caption_entities" in params:
        entities = params["caption_entities"]
        if not isinstance(entities, list) or len(entities) != 1:
            raise ExternalRequestError("invalid_publication_request")
        entity = entities[0]
        if (
            not isinstance(entity, dict)
            or entity.keys() != {"type", "offset", "length"}
            or entity["type"] != "bold"
            or type(entity["offset"]) is not int
            or entity["offset"] != 0
            or type(entity["length"]) is not int
            or not 0 < entity["length"] <= len(params["caption"].encode("utf-16-le")) // 2
        ):
            raise ExternalRequestError("invalid_publication_request")
        fields.append(("caption_entities", json.dumps(entities).encode("ascii")))
    boundary = uuid4().hex
    field_parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode("ascii")
        + value
        + b"\r\n"
        for name, value in fields
    ]
    body = b"".join(
        (
            *field_parts,
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; '
                f'filename="image.{extension}"\r\nContent-Type: {photo.media_type}\r\n\r\n'
            ).encode("ascii"),
            photo.content,
            f"\r\n--{boundary}--\r\n".encode("ascii"),
        )
    )
    return body, f"multipart/form-data; boundary={boundary}"


async def request_telegram_bot(
    method: TelegramMethod,
    content: bytes,
    *,
    scope: CredentialScope,
    credential_ref: CredentialReference | None = None,
    vault: CredentialVault | None = None,
    credential_sessions: async_sessionmaker[AsyncSession] | None = None,
    setup_token: SecretStr | None = None,
    attempt_id: UUID | None = None,
    photo: TelegramPhoto | None = None,
) -> ExternalResponse:
    """Запросить разрешённый метод Bot API через закреплённый HTTPS-адрес."""
    if scope.provider != "telegram" or scope.operation != "publish":
        raise ExternalRequestError("credential_scope")
    if (
        method not in _TELEGRAM_METHODS
        or not isinstance(content, bytes)
        or not 0 < len(content) <= _MAX_PUBLICATION_BYTES
        or ((method == "sendPhoto") != (photo is not None))
        or (
            method in _TELEGRAM_SEND_METHODS
            and (setup_token is not None or not isinstance(attempt_id, UUID))
        )
    ):
        raise ExternalRequestError("invalid_publication_request")
    if credential_ref is None:
        if not isinstance(setup_token, SecretStr):
            raise ExternalRequestError("credential_unavailable")
    else:
        if credential_ref.scope != scope:
            raise ExternalRequestError("credential_scope")
        if credential_ref.origin != TELEGRAM_BOT_ORIGIN:
            raise ExternalRequestError("credential_origin")
        if setup_token is not None or vault is None or credential_sessions is None:
            raise ExternalRequestError("credential_unavailable")
    endpoint = _parse_endpoint(f"{TELEGRAM_BOT_ORIGIN}/{method}")
    types = frozenset({"application/json"})
    content_type = "application/json"
    timeout = 12.0 if photo is not None else 5.0
    if photo is not None:
        content, content_type = _telegram_photo_body(content, photo)
    request_headers = {
        **_request_headers(None, types),
        "host": endpoint.authority,
        "content-type": content_type,
        "content-length": str(len(content)),
    }
    log_context = _EXTERNAL_REQUEST.set(True)
    try:
        async with asyncio.timeout(timeout):
            addresses = await _addresses(endpoint)
            secret = setup_token
            if credential_ref is not None and credential_sessions is not None:
                async with credential_sessions() as session:
                    secret = await _resolve_credential(scope, credential_ref, vault, session)
            if secret is None:
                raise ExternalRequestError("credential_unavailable")
            token = secret.get_secret_value()
            if _TELEGRAM_TOKEN.fullmatch(token) is None:
                raise ExternalRequestError("credential_unavailable")
            token_bytes = token.encode("ascii")
            if token_bytes in content:
                raise ExternalRequestError("invalid_publication_request")
            async with _pinned_exchange(
                endpoint,
                addresses,
                ssl_context=httpcore.default_ssl_context(),
                method="POST",
                url=f"{endpoint.origin}/bot{token}{endpoint.target}",
                headers=request_headers,
                content=content,
                timeout_seconds=timeout,
            ) as response:
                if response.status in _REDIRECTS:
                    raise ExternalRequestError("too_many_redirects")
                result = await _read_response(response, endpoint, types, 131_072)
                if token_bytes in result.body:
                    raise ExternalRequestError("unsupported_response")
                return ExternalResponse(
                    result.status_code, result.content_type, {}, result.body, result.url
                )
    except (TimeoutError, httpcore.TimeoutException):
        raise ExternalRequestError("timeout") from None
    except (
        httpcore.NetworkError,
        httpcore.ProtocolError,
        httpcore.UnsupportedProtocol,
        OSError,
        ValueError,
    ):
        raise ExternalRequestError("network_failed") from None
    finally:
        _EXTERNAL_REQUEST.reset(log_context)


async def request_viber_setup(
    method: ViberSetupMethod, token: SecretStr, *, callback_url: str | None = None
) -> ExternalResponse:
    """Выполнить настройку канала через фиксированный адрес Viber."""
    if method not in {"get_account_info", "set_webhook"} or (method == "set_webhook") != (
        callback_url is not None
    ):
        raise ExternalRequestError("invalid_publication_request")
    fields = {"url": callback_url} if callback_url is not None else {}
    return await _request_viber_channel(method, fields, token)


async def request_viber_control_post(
    credential_ref: CredentialReference,
    *,
    vault: CredentialVault,
    credential_sessions: async_sessionmaker[AsyncSession],
    sender_id: str,
    text: str,
) -> ExternalResponse:
    scope = credential_ref.scope
    if scope.provider != "viber" or scope.operation != "publish":
        raise ExternalRequestError("credential_scope")
    if credential_ref.origin != VIBER_CHANNEL_ORIGIN:
        raise ExternalRequestError("credential_origin")
    if credential_ref.revision is None or not sender_id or not 0 < len(text) <= 7000:
        raise ExternalRequestError("invalid_publication_request")

    async def resolve() -> SecretStr:
        async with credential_sessions() as session:
            return await _resolve_credential(scope, credential_ref, vault, session)

    return await _request_viber_channel(
        "post", {"from": sender_id, "type": "text", "text": text}, resolve
    )


async def _request_viber_channel(
    method: str,
    fields: Mapping[str, str],
    credential: SecretStr | Callable[[], Awaitable[SecretStr]],
) -> ExternalResponse:
    endpoint = _parse_endpoint(f"{VIBER_CHANNEL_ORIGIN}/pa/{method}")
    types = frozenset({"application/json"})
    log_context = _EXTERNAL_REQUEST.set(True)
    try:
        async with asyncio.timeout(10):
            addresses = await _addresses(endpoint)
            token = credential if isinstance(credential, SecretStr) else await credential()
            secret = token.get_secret_value()
            if not _VIBER_TOKEN.fullmatch(secret):
                raise ExternalRequestError("credential_unavailable")
            content = json.dumps({**fields, "auth_token": secret}, separators=(",", ":")).encode()
            if len(content) > _MAX_PUBLICATION_BYTES:
                raise ExternalRequestError("invalid_publication_request")
            headers = {
                **_request_headers(None, types),
                "host": endpoint.authority,
                "content-type": "application/json",
                "content-length": str(len(content)),
            }
            async with _pinned_exchange(
                endpoint,
                addresses,
                ssl_context=httpcore.default_ssl_context(),
                method="POST",
                url=endpoint.url,
                headers=headers,
                content=content,
                timeout_seconds=10,
            ) as response:
                if response.status in _REDIRECTS:
                    raise ExternalRequestError("too_many_redirects")
                result = await _read_response(response, endpoint, types, 131_072)
                if secret.encode("ascii") in result.body:
                    raise ExternalRequestError("unsupported_response")
                return ExternalResponse(
                    result.status_code, result.content_type, {}, result.body, result.url
                )
    except (TimeoutError, httpcore.TimeoutException):
        raise ExternalRequestError("timeout") from None
    except (httpcore.NetworkError, httpcore.ProtocolError, OSError, ValueError):
        raise ExternalRequestError("network_failed") from None
    finally:
        _EXTERNAL_REQUEST.reset(log_context)
