"""Проверка развёртывания, обработчика задач и бота редакции."""

import hmac
import json
import secrets

from pydantic import JsonValue, SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.db import create_engine, create_sessions
from aelev_media_engine.editorial_bot.linking import issue_telegram_invitation
from aelev_media_engine.editorial_bot.menu import configure_private_menu
from aelev_media_engine.editorial_bot.photo_transport import (
    EditorialBotTransportError,
    _exchange,
    _json_result,
)
from aelev_media_engine.editorial_bot.settings import EditorialBotSettings
from aelev_media_engine.inbound_models import InboundTickBatch
from aelev_media_engine.job_handlers import PROBE_KIND
from aelev_media_engine.job_models import Job, JobState
from aelev_media_engine.jobs import enqueue, utc_now
from aelev_media_engine.security.access import principal_for_actor
from aelev_media_engine.security.credentials import CredentialScope
from aelev_media_engine.security.egress import ExternalRequestError, request_external
from aelev_media_engine.security.models import Actor
from aelev_media_engine.setup_config import InstalledConfiguration
from aelev_media_engine.setup_db import InstallationError
from aelev_media_engine.setup_state import installation_proof

BOT_TOKEN = "AELEV_MEDIA_EDITORIAL_BOT_TOKEN"
BOT_NAME = "AELEV_MEDIA_EDITORIAL_BOT_USERNAME"
BOT_SECRET = "AELEV_MEDIA_EDITORIAL_BOT_WEBHOOK_SECRET"
BOT_WEBHOOK = "/webhooks/telegram-editorial"


async def confirm_web_address(origin: str) -> None:
    try:
        response = await request_external(
            CredentialScope("setup", "installation", "read"),
            f"{origin}/healthz",
            allowed_origins=(origin,),
            allowed_content_types=("application/json",),
            max_body_bytes=1024,
            timeout_seconds=42,
            max_redirects=0,
        )
        if response.status_code == 200 and json.loads(response.body).get("status") in (
            "ok",
            "installing",
            "awaiting_configuration",
        ):
            return
    except (ExternalRequestError, ValueError, AttributeError):
        pass
    raise InstallationError(
        "Приложение не ответило по этому адресу. Проверьте адрес и дождитесь первого запуска."
    )


async def confirm_deployment(origin: str, key: bytes) -> None:
    nonce = secrets.token_hex(16)
    try:
        response = await request_external(
            CredentialScope("setup", "installation", "read"),
            f"{origin}/internal/installation-proof?nonce={nonce}",
            allowed_origins=(origin,),
            headers={"X-AELEV-Installation-Probe": installation_proof(key, nonce, request=True)},
            adapter_headers=("x-aelev-installation-probe",),
            allowed_content_types=("application/json",),
            max_body_bytes=1024,
            timeout_seconds=42,
            max_redirects=0,
        )
        if response.status_code == 200:
            result = json.loads(response.body)
            proof = result.get("proof")
            if isinstance(proof, str) and hmac.compare_digest(
                proof.encode(), installation_proof(key, nonce).encode()
            ):
                if result.get("failure") == "storage":
                    raise InstallationError("Развёрнутый сервис не смог открыть бакет S3.")
                if result.get("failure") == "model":
                    raise InstallationError("Развёрнутый сервис не получил ответ модели.")
                return
    except InstallationError:
        raise
    except (ExternalRequestError, ValueError, AttributeError):
        pass
    raise InstallationError(
        "Сервис пока не подтвердил запуск. Проверьте адрес, параметры и состояние выкладки."
    )


async def _telegram(token: SecretStr, method: str, **payload: JsonValue) -> object:
    return _json_result(
        await _exchange(
            token, method="POST", path=f"/{method}", content=json.dumps(payload).encode()
        )
    )


async def identify_bot(token: SecretStr) -> str:
    try:
        result = await _telegram(token, "getMe")
        if isinstance(result, dict):
            username = result.get("username")
            if isinstance(username, str) and result.get("is_bot") is True:
                return EditorialBotSettings(bot_username=username).bot_username or ""
    except (EditorialBotTransportError, ValueError):
        pass
    raise InstallationError("Telegram не подтвердил токен. Скопируйте токен бота из BotFather.")


async def prepare_bot(token: SecretStr, origin: str, previous_origin: str | None = None) -> str:
    username = await identify_bot(token)
    try:
        webhook = await _telegram(token, "getWebhookInfo")
    except EditorialBotTransportError:
        raise InstallationError("Telegram не вернул настройки бота. Повторите проверку.") from None
    allowed = {"", origin + BOT_WEBHOOK}
    if previous_origin:
        allowed.add(previous_origin + BOT_WEBHOOK)
    if not isinstance(webhook, dict) or webhook.get("url") not in allowed:
        raise InstallationError("Бот уже подключён к другому адресу. Выберите свободного бота.")
    return username


async def register_editorial_bot(token: SecretStr, secret: SecretStr, origin: str) -> None:
    url = origin + BOT_WEBHOOK
    try:
        registered = await _telegram(
            token,
            "setWebhook",
            url=url,
            secret_token=secret.get_secret_value(),
            allowed_updates=["message", "callback_query"],
        )
        confirmed = await _telegram(token, "getWebhookInfo")
        if registered is not True or not isinstance(confirmed, dict) or confirmed.get("url") != url:
            raise InstallationError("Telegram не подтвердил адрес для приёма сообщений.")
        await configure_private_menu(token)
    except RuntimeError:
        raise InstallationError(
            "Telegram не подтвердил вебхук или меню. Повторите проверку."
        ) from None


async def attach_bot(config: InstalledConfiguration, session: AsyncSession) -> str | None:
    token = config.components.get(BOT_TOKEN)
    secret = config.components.get(BOT_SECRET)
    origin = config.deployment.public_url
    if token is None or secret is None or not origin or not origin.startswith("https://"):
        raise InstallationError("Для бота нужны токен и публичный адрес HTTPS.")
    actual_name = await prepare_bot(token, origin)
    if actual_name.lower() != config.runtime_values().get(BOT_NAME, "").lstrip("@").lower():
        raise InstallationError("Токен принадлежит другому боту.")
    await register_editorial_bot(token, secret, origin)

    actor = await _owner(session, config)
    if actor.telegram_user_id is not None:
        return None
    settings = EditorialBotSettings(
        bot_username=config.runtime_values()[BOT_NAME], webhook_secret=secret, public_origin=origin
    )
    invitation = await issue_telegram_invitation(
        session, await principal_for_actor(session, actor), actor.id, settings, now=utc_now()
    )
    return invitation.url


async def _owner(session: AsyncSession, config: InstalledConfiguration) -> Actor:
    actor = await session.scalar(
        select(Actor).where(Actor.login == config.owner_login, Actor.enabled).with_for_update()
    )
    if actor is None:
        raise InstallationError("Не найдена учётная запись первого администратора.")
    return actor


async def installation_checks(config: InstalledConfiguration) -> dict[str, bool]:
    engine = create_engine(config.database_settings())
    try:
        async with create_sessions(engine).begin() as session:
            probe = await enqueue(
                session,
                kind=PROBE_KIND,
                idempotency_key=f"installation:{config.identity}:{config.version}",
                payload={},
                now=utc_now(),
            )
            job = await session.get(Job, probe.id)
            assert job is not None
            worked = job.state == JobState.SUCCEEDED
            if config.worker.mode == "external" and worked:
                worked = (
                    await session.scalar(
                        select(InboundTickBatch.event_id)
                        .where(InboundTickBatch.completed_at >= job.created_at)
                        .limit(1)
                    )
                    is not None
                )
            linked = (
                not config.components.get(BOT_TOKEN)
                or (await _owner(session, config)).telegram_user_id is not None
            )
            return {"worker_ready": worked, "bot_ready": linked}
    finally:
        await engine.dispose()
