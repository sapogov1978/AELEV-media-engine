import asyncio
import base64
import json
import os
import shutil
import signal
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from tempfile import TemporaryDirectory
from typing import Annotated, Literal, Self
from uuid import UUID
from weakref import WeakKeyDictionary

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    RootModel,
    SecretStr,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)

from aelev_media_engine.editorial.images import IMAGE_MEDIA_TYPES, MAX_IMAGE_BYTES

_CLIENT = "media-engine-whatsapp"
PAIRING_TIMEOUT = 180
_RUN_TIMEOUT = 18
_START_TIMEOUT = 2
_MAX_CLIENTS = 2
_MAX_SNAPSHOT_BYTES = 1024 * 1024
_MAX_SNAPSHOT_TEXT = 4 * ((_MAX_SNAPSHOT_BYTES + 2) // 3)
_MAX_INPUT_BYTES = 9 * 1024 * 1024
_MAX_FRAME_BYTES = _MAX_SNAPSHOT_TEXT + 64 * 1024
_MAX_QR_TEXT = 32 * 1024
_QR_PREFIX = "data:image/png;base64,"
_CODES = frozenset(
    {
        "invalid_request",
        "invalid_session",
        "connect_failed",
        "pairing_expired",
        "pairing_failed",
        "channel_unavailable",
        "not_channel_admin",
        "channel_mismatch",
        "rate_limited",
        "session_unavailable",
        "media_failed",
        "send_unconfirmed",
        "lookup_unconfirmed",
    }
)
_SLOTS: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = WeakKeyDictionary()

ChannelCode = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{12,128}$")]
ChannelId = Annotated[str, StringConstraints(pattern=r"^[1-9][0-9]{0,31}@newsletter$")]
ChannelName = Annotated[str, StringConstraints(min_length=1, max_length=300)]
_Reference = Annotated[str, StringConstraints(min_length=1, max_length=128)]
_CODE_VALIDATOR: TypeAdapter[str] = TypeAdapter(ChannelCode)


class WhatsAppClientError(RuntimeError):
    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class Channel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    code: ChannelCode
    jid: ChannelId
    name: ChannelName


def _snapshot_value(snapshot: SecretStr | None) -> SecretStr | None:
    if snapshot is None:
        return None
    raw = snapshot.get_secret_value()
    if not 0 < len(raw) <= _MAX_SNAPSHOT_TEXT:
        raise ValueError("invalid_session")
    encoded = base64.b64decode(raw, validate=True)
    if len(encoded) > _MAX_SNAPSHOT_BYTES or not encoded.startswith(b"\x1f\x8b\x08"):
        raise ValueError("invalid_session")
    return snapshot


def _client_reason(reason: object) -> str | None:
    if reason is None:
        return None
    if isinstance(reason, str) and reason in _CODES:
        return reason
    return "client_failed"


class PairingFrame(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    event: Literal["qr", "linked", "error"]
    qr: str | None = Field(default=None, repr=False, exclude=True, max_length=_MAX_QR_TEXT)
    expires_in: int | None = Field(default=None, ge=1, le=PAIRING_TIMEOUT, strict=True)
    session: SecretStr | None = Field(default=None, repr=False, exclude=True)
    channels: tuple[Channel, ...] = ()
    reason: str | None = None

    @field_validator("session")
    @classmethod
    def check_snapshot(cls, snapshot: SecretStr | None) -> SecretStr | None:
        return _snapshot_value(snapshot)

    @field_validator("reason", mode="before")
    @classmethod
    def check_reason(cls, reason: object) -> str | None:
        return _client_reason(reason)

    @model_validator(mode="after")
    def check_event(self) -> Self:
        if self.event == "qr":
            if self.qr is None or self.expires_in is None or not self.qr.startswith(_QR_PREFIX):
                raise ValueError("invalid_response")
            png = base64.b64decode(self.qr[len(_QR_PREFIX) :], validate=True)
            if not png.startswith(b"\x89PNG\r\n\x1a\n"):
                raise ValueError("invalid_response")
            if self.session is not None or self.channels or self.reason is not None:
                raise ValueError("invalid_response")
        elif self.qr is not None or self.expires_in is not None:
            raise ValueError("invalid_response")
        elif self.event == "linked":
            if self.session is None or not self.channels or self.reason is not None:
                raise ValueError("invalid_response")
        elif self.reason is None or self.session is not None or self.channels:
            raise ValueError("invalid_response")
        return self


@dataclass(frozen=True)
class RunRequest:
    operation: Literal["inspect", "publish", "lookup"]
    code: str
    channel_id: str | None = None
    attempt_id: UUID | None = None
    text: str | None = field(default=None, repr=False)
    photo: bytes | None = field(default=None, repr=False)
    media_type: str | None = None
    reference: str | None = field(default=None, repr=False)
    post_id: str | None = None


class RunResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    event: Literal["result"] = "result"
    state: Literal["ready", "accepted", "published", "unknown", "refused"]
    session: SecretStr | None = Field(default=None, repr=False, exclude=True)
    channel_id: ChannelId | None = None
    name: ChannelName | None = None
    subscriber_count: int | None = Field(default=None, ge=0, le=2**63 - 1, strict=True)
    reference: _Reference | None = None
    post_id: _Reference | None = None
    published_at: datetime | None = None
    reason: str | None = None

    @field_validator("session")
    @classmethod
    def check_snapshot(cls, snapshot: SecretStr | None) -> SecretStr | None:
        return _snapshot_value(snapshot)

    @field_validator("reason", mode="before")
    @classmethod
    def check_reason(cls, reason: object) -> str | None:
        return _client_reason(reason)

    @model_validator(mode="after")
    def check_result(self) -> Self:
        if self.state == "ready" and (self.channel_id is None or self.name is None):
            raise ValueError("invalid_response")
        if self.state == "accepted" and self.reference is None:
            raise ValueError("invalid_response")
        if self.state == "published" and (
            self.reference is None
            or self.post_id is None
            or self.published_at is None
            or self.published_at.utcoffset() is None
        ):
            raise ValueError("invalid_response")
        return self


class _ErrorFrame(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event: Literal["error"]
    reason: str

    @field_validator("reason", mode="before")
    @classmethod
    def check_reason(cls, reason: object) -> str:
        return _client_reason(reason) or "client_failed"


class _RunFrame(RootModel[Annotated[RunResult | _ErrorFrame, Field(discriminator="event")]]):
    pass


def available() -> bool:
    return shutil.which(_CLIENT) is not None


def _slots() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    slots = _SLOTS.get(loop)
    if slots is None:
        slots = _SLOTS[loop] = asyncio.Semaphore(_MAX_CLIENTS)
    return slots


async def _stop(process: asyncio.subprocess.Process) -> None:
    if process.returncode is None:
        with suppress(ProcessLookupError, PermissionError):
            if os.name == "posix":
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except PermissionError:
                    process.kill()
            else:
                process.kill()
    if process.stdout is not None:
        with suppress(RuntimeError):
            while await process.stdout.read(65_536):
                pass
    await process.wait()


class _Process:
    def __init__(
        self,
        process: asyncio.subprocess.Process,
        directory: TemporaryDirectory[str],
        slots: asyncio.Semaphore,
        timeout: int,
    ) -> None:
        self._process = process
        self._directory = directory
        self._slots = slots
        self._cleanup: asyncio.Task[None] | None = None
        self._expired = False
        self._watchdog = asyncio.get_running_loop().call_later(timeout, self._expire)

    def _expire(self) -> None:
        self._expired = True
        self._start_cleanup()

    def _start_cleanup(self) -> asyncio.Task[None]:
        if self._cleanup is None:
            self._watchdog.cancel()
            self._cleanup = asyncio.create_task(self._finish())
        return self._cleanup

    async def _finish(self) -> None:
        try:
            await _stop(self._process)
        finally:
            try:
                self._directory.cleanup()
            finally:
                self._slots.release()

    async def write(self, payload: dict[str, object]) -> None:
        encoded = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("ascii")
        if len(encoded) >= _MAX_INPUT_BYTES:
            raise WhatsAppClientError("invalid_request")
        stdin = self._process.stdin
        assert stdin is not None
        try:
            stdin.write(encoded + b"\n")
            await stdin.drain()
            stdin.close()
        except (ConnectionError, OSError):
            raise WhatsAppClientError("client_failed") from None

    async def read(self) -> bytes:
        if self._expired:
            raise WhatsAppClientError("client_timeout")
        stdout = self._process.stdout
        assert stdout is not None
        try:
            frame = await stdout.readuntil(b"\n")
        except asyncio.IncompleteReadError:
            reason = "client_timeout" if self._expired else "invalid_response"
            raise WhatsAppClientError(reason) from None
        except asyncio.LimitOverrunError:
            raise WhatsAppClientError("invalid_response") from None
        if len(frame) > _MAX_FRAME_BYTES:
            raise WhatsAppClientError("invalid_response")
        return frame

    async def close(self) -> None:
        await asyncio.shield(self._start_cleanup())


async def _launch(command: Literal["pair", "run"], timeout: int) -> _Process:
    path = shutil.which(_CLIENT)
    if path is None:
        raise WhatsAppClientError("client_unavailable")
    slots = _slots()
    try:
        await asyncio.wait_for(slots.acquire(), _START_TIMEOUT)
    except TimeoutError:
        raise WhatsAppClientError("client_busy") from None
    try:
        directory = TemporaryDirectory(prefix="media-engine-whatsapp-")
    except OSError:
        slots.release()
        raise WhatsAppClientError("client_unavailable") from None
    start = asyncio.create_task(
        asyncio.create_subprocess_exec(
            path,
            command,
            env={"TMPDIR": directory.name, "GOMEMLIMIT": "96MiB"},
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=_MAX_FRAME_BYTES,
            start_new_session=os.name == "posix",
        )
    )
    try:
        process = await asyncio.shield(start)
    except (OSError, asyncio.CancelledError) as exc:
        try:
            with suppress(OSError):
                await _stop(await start)
        finally:
            directory.cleanup()
            slots.release()
        if isinstance(exc, OSError):
            raise WhatsAppClientError("client_unavailable") from None
        raise
    return _Process(process, directory, slots, timeout)


class PairingProcess:
    def __init__(self, process: _Process, targets: tuple[str, ...]) -> None:
        self._process = process
        self._targets = set(targets)

    async def read(self) -> PairingFrame:
        try:
            frame = PairingFrame.model_validate_json(await self._process.read())
            if frame.event == "linked":
                codes = {channel.code for channel in frame.channels}
                if codes != self._targets or len(codes) != len(frame.channels):
                    raise WhatsAppClientError("invalid_response")
        except (ValidationError, WhatsAppClientError) as exc:
            reason = exc.reason if isinstance(exc, WhatsAppClientError) else "invalid_response"
            frame = PairingFrame.model_construct(event="error", reason=reason)
        except asyncio.CancelledError:
            await self.close()
            raise
        if frame.event != "qr":
            await self.close()
        return frame

    async def close(self) -> None:
        await self._process.close()


async def start_pairing(targets: tuple[str, ...]) -> PairingProcess:
    if not targets or len(set(targets)) != len(targets):
        raise WhatsAppClientError("invalid_request")
    try:
        for code in targets:
            _CODE_VALIDATOR.validate_python(code, strict=True)
    except ValidationError:
        raise WhatsAppClientError("invalid_request") from None
    process = await _launch("pair", PAIRING_TIMEOUT)
    try:
        await process.write({"targets": targets})
    except (WhatsAppClientError, asyncio.CancelledError):
        await process.close()
        raise
    return PairingProcess(process, targets)


class _RunPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation: Literal["inspect", "publish", "lookup"]
    code: ChannelCode
    channel_id: ChannelId | None = None
    attempt_id: UUID | None = None
    text: str | None = Field(default=None, max_length=65_536)
    media_type: str | None = None
    reference: _Reference | None = None
    post_id: str | None = Field(default=None, pattern=r"^[1-9][0-9]{0,18}$")


def _run_payload(snapshot: SecretStr, request: RunRequest) -> dict[str, object]:
    try:
        _snapshot_value(snapshot)
        request_data = _RunPayload(
            operation=request.operation,
            code=request.code,
            channel_id=request.channel_id,
            attempt_id=request.attempt_id,
            text=request.text,
            media_type=request.media_type,
            reference=request.reference,
            post_id=request.post_id,
        )
    except ValueError:
        raise WhatsAppClientError("invalid_request") from None
    if request.post_id is not None and (request.operation != "lookup" or request.reference):
        raise WhatsAppClientError("invalid_request")
    if request.operation != "inspect" and (
        request.channel_id is None or request.attempt_id is None or not request.text
    ):
        raise WhatsAppClientError("invalid_request")
    if request.photo is not None and (
        not 0 < len(request.photo) <= MAX_IMAGE_BYTES
        or request.media_type not in IMAGE_MEDIA_TYPES.values()
    ):
        raise WhatsAppClientError("invalid_request")
    if request.photo is None and request.media_type is not None:
        raise WhatsAppClientError("invalid_request")
    payload = request_data.model_dump(mode="json", exclude_none=True)
    payload["session"] = snapshot.get_secret_value()
    if request.photo is not None:
        payload["photo"] = base64.b64encode(request.photo).decode("ascii")
    return payload


async def run(snapshot: SecretStr, request: RunRequest) -> RunResult:
    payload = _run_payload(snapshot, request)
    process = await _launch("run", _RUN_TIMEOUT)
    try:
        await process.write(payload)
        try:
            frame = _RunFrame.model_validate_json(await process.read()).root
        except ValidationError:
            raise WhatsAppClientError("invalid_response") from None
        if isinstance(frame, _ErrorFrame):
            raise WhatsAppClientError(frame.reason)
        return frame
    finally:
        await process.close()
