"""Credentials never reach debug logs: get_config values, botocore requests."""

import logging
from unittest.mock import patch

import pytest

from app.core.logger import logger
from app.services.live_config import store


@pytest.fixture
def debug_lines():
    lines: list = []
    sink = logger.add(lambda m: lines.append(str(m)), level="DEBUG")
    yield lines
    logger.remove(sink)


@pytest.mark.parametrize(
    "key",
    [
        "KB_BEDROCK_API_KEY",
        "DEVCYCLE_SERVER_KEY",
        "JWT_SECRET",
        "ACCESS_TOKEN",
        "POSTGRES_PASSWORD",
        "AWS_CREDENTIALS",
    ],
)
async def test_secret_values_redacted(key, debug_lines):
    with (
        patch.object(store, "ENABLE_REDIS_DYNAMIC_CONFIG", False),
        patch.object(store, "get_env_value", return_value="ABSK-very-secret"),
    ):
        assert await store.get_config(key, "", str) == "ABSK-very-secret"
    joined = "".join(debug_lines)
    assert "ABSK-very-secret" not in joined and "<redacted>" in joined


@pytest.mark.parametrize("key", ["KB_MAX_TOKENS", "KB_BEDROCK_REGION", "KEYWORD_BOOST"])
async def test_ordinary_values_still_logged(key, debug_lines):
    with (
        patch.object(store, "ENABLE_REDIS_DYNAMIC_CONFIG", False),
        patch.object(store, "get_env_value", return_value="ap-south-1"),
    ):
        await store.get_config(key, "", str)
    assert "ap-south-1" in "".join(debug_lines)


async def test_unset_secret_shows_empty(debug_lines):
    with (
        patch.object(store, "ENABLE_REDIS_DYNAMIC_CONFIG", False),
        patch.object(store, "get_env_value", return_value=None),
    ):
        await store.get_config("KB_BEDROCK_API_KEY", "", str)
    assert "Using default value -> " in "".join(debug_lines)
    assert "<redacted>" not in "".join(debug_lines)


def test_botocore_debug_is_off():
    for name in ("botocore", "aiobotocore", "boto3"):
        assert not logging.getLogger(name).isEnabledFor(logging.DEBUG), name
