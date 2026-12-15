import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest


def test_compose_passes_runtime_settings_only_to_their_consumers(tmp_path: Path) -> None:
    docker = shutil.which("docker")
    if not docker or subprocess.run([docker, "compose", "version"], capture_output=True).returncode:
        pytest.skip("Для проверки конфигурации нужен Docker Compose")

    shared = {
        "AELEV_MEDIA_OPENAI_API_BASE": "https://model.example.org/v1",
        "AELEV_MEDIA_OPENAI_DEVELOPMENT_REVIEWER_MODEL": "gpt-6.2-sol",
        "AELEV_MEDIA_OPENAI_DEVELOPMENT_REVIEWER_EFFORT": "xhigh",
        "AELEV_MEDIA_IMAGE_S3_BUCKET": "test-bucket",
        "AELEV_MEDIA_EDITORIAL_BOT_TOKEN": "test-bot",
    }
    web_only = {"AELEV_MEDIA_BOOTSTRAP_TOKEN": "test-bootstrap", "AELEV_MEDIA_TICK_SECRET": "tick"}
    local_only = {
        "AELEV_MEDIA_TEST_DATABASE_URL": "test-db",
        "AELEV_MEDIA_RESTORE_DATABASE_URL": "restore-db",
        "AELEV_MEDIA_RENDER_API_KEY": "provider-management",
    }
    settings = shared | web_only | local_only
    env_file = tmp_path / "fixture.env"
    env_file.write_text("".join(f"{key}={value}\n" for key, value in settings.items()))
    result = subprocess.check_output(
        [
            docker,
            "compose",
            "--env-file",
            str(env_file),
            "--profile",
            "worker",
            "-f",
            str(Path(__file__).resolve().parents[1] / "compose.yaml"),
            "config",
            "--format",
            "json",
        ],
        env={k: v for k, v in os.environ.items() if not k.startswith(("AELEV_MEDIA_", "COMPOSE_"))},
    )
    services = json.loads(result)["services"]
    for name in ("web", "worker"):
        supplied = services[name]["environment"]
        assert shared.items() <= supplied.items()
        assert local_only.keys().isdisjoint(supplied)
        assert supplied.get("AELEV_MEDIA_CREDENTIAL_KEYS_JSON") is None
    assert web_only.items() <= services["web"]["environment"].items()
    assert web_only.keys().isdisjoint(services["worker"]["environment"])
    assert set(services["migrate"]["environment"]) == {"AELEV_MEDIA_DATABASE_URL"}
