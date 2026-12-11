import asyncio
import base64
import gzip
import json
import sys
from pathlib import Path
from textwrap import dedent
from uuid import UUID

import pytest
from pydantic import SecretStr

from aelev_media_engine.adapters.whatsapp import transport
from aelev_media_engine.adapters.whatsapp.transport import RunRequest, WhatsAppClientError

_CODE = "0029VbEFy5gIXnlrajvuE010"
_CHANNEL_ID = "120363000123456789@newsletter"
_SNAPSHOT = base64.b64encode(gzip.compress(b"test device")).decode("ascii")
_QR = "data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\ntest").decode("ascii")


def _install_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, program: str) -> None:
    client = tmp_path / "media-engine-whatsapp"
    client.write_text(f"#!{sys.executable}\n" + dedent(program), encoding="utf-8")
    client.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("AELEV_MEDIA_CREDENTIAL_KEYS_JSON", "internal-test-secret")


async def test_pairing_stream_binds_requested_channels_and_masks_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_client(
        tmp_path,
        monkeypatch,
        f"""
        import json, os, sys
        assert sys.argv[1:] == ["pair"]
        assert "AELEV_MEDIA_CREDENTIAL_KEYS_JSON" not in os.environ
        assert json.load(sys.stdin) == {{"targets": [{_CODE!r}]}}
        print(json.dumps({{"event":"qr","qr":{_QR!r},"expires_in":30}}), flush=True)
        print(json.dumps({{"event":"linked","session":{_SNAPSHOT!r},"channels": [
            {{"code":{_CODE!r},"jid":{_CHANNEL_ID!r},"name":"Editorial Channel"}}
        ]}}), flush=True)
        """,
    )
    assert transport.available()
    process = await transport.start_pairing((_CODE,))
    try:
        qr = await process.read()
        assert qr.event == "qr" and qr.qr == _QR and qr.expires_in == 30
        assert _QR not in repr(qr)
        linked = await process.read()
        assert linked.event == "linked" and linked.session == SecretStr(_SNAPSHOT)
        assert linked.channels[0].jid == _CHANNEL_ID
        assert _SNAPSHOT not in repr(linked)
        assert linked.model_dump().keys().isdisjoint({"session", "qr"})
    finally:
        await process.close()


async def test_pairing_rejects_channels_outside_requested_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_client(
        tmp_path,
        monkeypatch,
        f"""
        import json, sys
        json.load(sys.stdin)
        print(json.dumps({{"event":"linked","session":{_SNAPSHOT!r},"channels": [
            {{"code":"different-channel","jid":{_CHANNEL_ID!r},"name":"Different Channel"}}
        ]}}), flush=True)
        """,
    )
    process = await transport.start_pairing((_CODE,))
    try:
        frame = await process.read()
        assert (frame.event, frame.reason, frame.session) == ("error", "invalid_response", None)
    finally:
        await process.close()


async def test_run_sends_only_one_request_on_stdin_and_returns_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempt_id = UUID("1c2f88b9-7f46-4ad2-953a-2dbafd800561")
    photo = b"test PNG bytes"
    expected = {
        "operation": "publish",
        "session": _SNAPSHOT,
        "code": _CODE,
        "channel_id": _CHANNEL_ID,
        "attempt_id": str(attempt_id),
        "text": "Тест",
        "photo": base64.b64encode(photo).decode("ascii"),
        "media_type": "image/png",
    }
    _install_client(
        tmp_path,
        monkeypatch,
        f"""
        import json, os, sys
        assert sys.argv[1:] == ["run"]
        assert "AELEV_MEDIA_CREDENTIAL_KEYS_JSON" not in os.environ
        assert json.load(sys.stdin) == json.loads({json.dumps(expected)!r})
        print(json.dumps({{"event":"result","state":"accepted",
                         "session":{_SNAPSHOT!r},"reference":"A012345678901234567890:42"}}))
        """,
    )
    result = await transport.run(
        SecretStr(_SNAPSHOT),
        RunRequest(
            operation="publish",
            code=_CODE,
            channel_id=_CHANNEL_ID,
            attempt_id=attempt_id,
            text="Тест",
            photo=photo,
            media_type="image/png",
        ),
    )
    assert result.state == "accepted"
    assert result.reference == "A012345678901234567890:42"
    assert result.session == SecretStr(_SNAPSHOT)
    assert "session" not in result.model_dump()


async def test_run_reaps_client_after_cancel_and_clears_work_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid_path = tmp_path / "started.txt"
    _install_client(
        tmp_path,
        monkeypatch,
        f"""
        import json, os, pathlib, sys, time
        json.load(sys.stdin)
        directory = pathlib.Path(os.environ["TMPDIR"])
        (directory / "unprocessed-snapshot").write_text("sensitive mock data")
        pathlib.Path({str(pid_path)!r}).write_text(str(directory))
        time.sleep(120)
        """,
    )
    task = asyncio.create_task(transport.run(SecretStr(_SNAPSHOT), RunRequest("inspect", _CODE)))
    try:
        async with asyncio.timeout(5):
            while not pid_path.exists():
                await asyncio.sleep(0.01)
        directory = Path(pid_path.read_text())
        assert (directory / "unprocessed-snapshot").exists()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not directory.exists()


async def test_run_rejects_oversized_output_and_hides_unexpected_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_client(
        tmp_path,
        monkeypatch,
        f"""
        import json, sys
        json.load(sys.stdin)
        sys.stdout.buffer.write(b"A" * ({transport._MAX_FRAME_BYTES} + 1))
        """,
    )
    with pytest.raises(WhatsAppClientError, match="^invalid_response$"):
        async with asyncio.timeout(5):
            await transport.run(SecretStr(_SNAPSHOT), RunRequest("inspect", _CODE))

    _install_client(
        tmp_path,
        monkeypatch,
        f"""
        import json, sys
        json.load(sys.stdin)
        print(json.dumps({{"event":"error","reason":{_SNAPSHOT!r}}}))
        """,
    )
    with pytest.raises(WhatsAppClientError, match="^client_failed$"):
        await transport.run(SecretStr(_SNAPSHOT), RunRequest("inspect", _CODE))


async def test_run_interrupts_client_that_exceeds_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(transport, "_RUN_TIMEOUT", 0.1)
    _install_client(
        tmp_path,
        monkeypatch,
        """
        import json, sys, time
        json.load(sys.stdin)
        time.sleep(120)
        """,
    )
    with pytest.raises(WhatsAppClientError, match="^client_timeout$"):
        async with asyncio.timeout(5):
            await transport.run(SecretStr(_SNAPSHOT), RunRequest("inspect", _CODE))
