"""aws_bedrock embeddings: wire format, 768 cut, order, retries, auth, wiring."""

import asyncio
import json
import math
import os
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from botocore.exceptions import (
    ClientError,
    EndpointConnectionError,
    NoCredentialsError,
    ParamValidationError,
)
from fastapi import HTTPException

from app.schemas.breeze_buddy.auth import UserInfo, UserRole
from app.schemas.breeze_buddy.knowledge_base import (
    CreateKnowledgeBaseRequest,
    EmbeddingConfig,
)
from app.services.embeddings import (
    TARGET_DIMENSIONS,
    bedrock_provider as bp,
    get_embedding_provider,
)

MODEL = "amazon.titan-embed-text-v2:0"


class _Body:
    def __init__(self, payload):
        self._payload = payload

    async def read(self):
        return json.dumps(self._payload).encode()


class _Client:
    """bedrock-runtime client stand-in; ``reply(body)`` -> (status, payload,
    delay) or an exception to raise. Records calls and requests in flight."""

    def __init__(self, reply):
        self.calls = []
        self.in_flight = 0
        self.max_in_flight = 0
        self._reply = reply

    async def invoke_model(self, modelId, body, contentType, accept):
        parsed = json.loads(body)
        self.calls.append(
            {
                "modelId": modelId,
                "body": parsed,
                "contentType": contentType,
                "accept": accept,
            }
        )
        outcome = self._reply(parsed)
        if isinstance(outcome, Exception):
            raise outcome
        status, payload, delay = outcome
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            await asyncio.sleep(delay)
        finally:
            self.in_flight -= 1
        if status != 200:
            response: Any = {
                "Error": {"Code": payload.get("code", ""), "Message": "x"},
                "ResponseMetadata": {"HTTPStatusCode": status},
            }
            raise ClientError(
                response,
                "InvokeModel",
            )
        return {"body": _Body(payload)}


def _vector(seed: int) -> list[float]:
    """Deterministic 1024-dim Titan-shaped vector, tagged by ``seed``."""
    return [float(seed)] + [((i * 7 + seed) % 13) - 6.0 for i in range(1, 1024)]


def _ok(body):
    seed = int(body["inputText"].split(":")[1])
    return 200, {"embedding": _vector(seed), "inputTextTokenCount": 3}, 0.0


@pytest.fixture
def region():
    with patch.object(bp, "KB_BEDROCK_REGION", AsyncMock(return_value="ap-south-1")):
        yield


@pytest.fixture
def with_key(region):
    with patch.object(bp, "KB_BEDROCK_API_KEY", AsyncMock(return_value="test-key")):
        yield


@pytest.fixture
def no_key(region):
    with patch.object(bp, "KB_BEDROCK_API_KEY", AsyncMock(return_value="")):
        yield


@pytest.fixture(autouse=True)
def fresh_client_cache():
    bp._client = None
    yield
    bp._client = None


def _use(client):
    return patch.object(bp, "_get_client", AsyncMock(return_value=client))


# ---------------------------------------------------------------- wire format


async def test_request_shape(with_key):
    client = _Client(_ok)
    with _use(client) as get_client:
        await bp.BedrockEmbeddingProvider(MODEL).embed(["t:1"], input_type="query")
    get_client.assert_awaited_once_with("ap-south-1", "test-key")
    assert client.calls == [
        {
            "modelId": MODEL,
            "body": {"inputText": "t:1", "dimensions": 1024, "normalize": True},
            "contentType": "application/json",
            "accept": "application/json",
        }
    ]


async def test_vectors_cut_to_768_unit_length_in_input_order(with_key):
    # later inputs answer first: output order must still follow input order
    def reply(body):
        seed = int(body["inputText"].split(":")[1])
        return 200, {"embedding": _vector(seed)}, 0.05 / seed

    with _use(_Client(reply)):
        out = await bp.BedrockEmbeddingProvider(MODEL).embed(
            [f"t:{n}" for n in (1, 2, 3, 4)]
        )
    assert len(out) == 4
    for n, vec in zip((1, 2, 3, 4), out):
        assert len(vec) == TARGET_DIMENSIONS
        assert math.isclose(math.sqrt(sum(v * v for v in vec)), 1.0, rel_tol=1e-6)
        expected = _vector(n)[:TARGET_DIMENSIONS]
        norm = math.sqrt(sum(v * v for v in expected))
        assert math.isclose(vec[0], expected[0] / norm, rel_tol=1e-9)


async def test_empty_input_makes_no_request(with_key):
    with _use(_Client(_ok)) as get_client:
        assert await bp.BedrockEmbeddingProvider(MODEL).embed([]) == []
    get_client.assert_not_awaited()


async def test_batch_respects_concurrency_cap(with_key):
    client = _Client(lambda body: (200, {"embedding": _vector(1)}, 0.01))
    with _use(client):
        out = await bp.BedrockEmbeddingProvider(MODEL).embed(
            [f"t:{n}" for n in range(40)]
        )
    assert len(out) == 40
    assert 1 < client.max_in_flight <= bp._MAX_CONCURRENCY


# ---------------------------------------------------------------- retries


async def test_documents_retry_throttling_then_succeed(with_key):
    attempts = {"n": 0}

    def reply(body):
        attempts["n"] += 1
        if attempts["n"] < 3:
            return 429, {"code": "ThrottlingException"}, 0.0
        return _ok(body)

    client = _Client(reply)
    with _use(client), patch.object(bp, "_BACKOFF_SECONDS", 0.0):
        out = await bp.BedrockEmbeddingProvider(MODEL).embed(
            ["t:5"], input_type="document"
        )
    assert len(out) == 1 and len(client.calls) == 3


async def test_documents_retry_transport_errors(with_key):
    attempts = {"n": 0}

    def reply(body):
        attempts["n"] += 1
        if attempts["n"] == 1:
            return EndpointConnectionError(endpoint_url="https://bedrock-runtime")
        return _ok(body)

    client = _Client(reply)
    with _use(client), patch.object(bp, "_BACKOFF_SECONDS", 0.0):
        assert len(await bp.BedrockEmbeddingProvider(MODEL).embed(["t:2"])) == 1
    assert len(client.calls) == 2


async def test_deterministic_sdk_errors_do_not_retry(with_key):
    client = _Client(lambda body: ParamValidationError(report="bad body"))
    with _use(client), patch.object(bp, "_BACKOFF_SECONDS", 0.0):
        with pytest.raises(RuntimeError, match="ParamValidationError"):
            await bp.BedrockEmbeddingProvider(MODEL).embed(
                ["t:1"], input_type="document"
            )
    assert len(client.calls) == 1


async def test_queries_never_retry(with_key):
    client = _Client(lambda body: (429, {"code": "ThrottlingException"}, 0.0))
    with _use(client):
        with pytest.raises(RuntimeError, match="429"):
            await bp.BedrockEmbeddingProvider(MODEL).embed(["t:1"], input_type="query")
    assert len(client.calls) == 1


async def test_client_errors_do_not_retry(with_key):
    client = _Client(lambda body: (400, {"code": "ValidationException"}, 0.0))
    with _use(client):
        with pytest.raises(RuntimeError, match="400"):
            await bp.BedrockEmbeddingProvider(MODEL).embed(
                ["t:1"], input_type="document"
            )
    assert len(client.calls) == 1


# ---------------------------------------------------------------- auth


async def test_no_key_uses_credential_chain(no_key):
    with _use(_Client(_ok)) as get_client:
        await bp.BedrockEmbeddingProvider(MODEL).embed(["t:1"], input_type="query")
    get_client.assert_awaited_once_with("ap-south-1", "")


async def test_no_credentials_explains_both_options(no_key):
    with _use(_Client(lambda body: NoCredentialsError())):
        with pytest.raises(ValueError, match="workload identity .*KB_BEDROCK_API_KEY"):
            await bp.BedrockEmbeddingProvider(MODEL).embed(["t:1"])


def test_credential_chain_config_is_sigv4_and_key_config_is_bearer():
    chain, keyed = bp._client_config(""), bp._client_config("k")
    assert getattr(chain, "signature_version") is None  # botocore default: SigV4
    assert getattr(keyed, "signature_version") == "bearer"
    assert getattr(chain, "retries")["max_attempts"] == 1


def test_session_for_key_feeds_the_key_privately():
    session = bp._session_for("secret-key")
    provider = session._session.get_component("token_provider")
    token = provider.load_token(signing_name="bedrock")
    assert token is not None and token.token == "secret-key"
    assert "AWS_BEARER_TOKEN_BEDROCK" not in os.environ


def test_session_without_key_is_the_llms_shared_default_chain():
    from app.ai.voice.llm import bedrock as llm_bedrock

    assert bp._session_for("") is llm_bedrock._default_chain_session()
    assert bp._session_for("k1") is not bp._session_for("k1")  # private per key


def test_auth_id_never_contains_the_key():
    assert bp._auth_id("") == "credential_chain"
    assert "secret-key" not in bp._auth_id("secret-key")
    assert bp._auth_id("a") != bp._auth_id("b")


async def test_client_reused_and_replaced_on_key_rotation():
    built, closed = [], []

    class _CM:
        async def __aenter__(self):
            client = object.__new__(type("C", (), {"__aexit__": _close}))
            built.append(client)
            return client

    async def _close(self, *exc):
        closed.append(self)

    class _Sess:
        def client(self, *args, **kwargs):
            return _CM()

    with patch.object(bp, "_session_for", return_value=_Sess()):
        first = await bp._get_client("ap-south-1", "key-1")
        assert await bp._get_client("ap-south-1", "key-1") is first
        rotated = await bp._get_client("ap-south-1", "key-2")
    assert rotated is not first and len(built) == 2
    assert closed == []  # in-flight embeds may still hold the old client
    assert bp._client is not None and bp._client[1] is rotated


# ---------------------------------------------------------------- wiring


def test_unsupported_model_rejected_at_construction():
    with pytest.raises(ValueError, match="Unsupported aws_bedrock embedding model"):
        bp.BedrockEmbeddingProvider("cohere.embed-multilingual-v3")


def test_registry_resolves_aws_bedrock():
    provider = get_embedding_provider(
        EmbeddingConfig(provider="aws_bedrock", model=MODEL)
    )
    assert isinstance(provider, bp.BedrockEmbeddingProvider)
    assert provider.model == MODEL


@pytest.mark.parametrize(
    "config, message",
    [
        (
            EmbeddingConfig(provider="aws_bedrok", model=MODEL),
            "Unknown embedding provider",
        ),
        (
            EmbeddingConfig(
                provider="aws_bedrock", model="cohere.embed-multilingual-v3"
            ),
            "Unsupported aws_bedrock embedding model",
        ),
    ],
)
async def test_create_kb_rejects_bad_embedding_config(config, message):
    from app.api.routers.breeze_buddy.knowledge_base import handlers

    request = CreateKnowledgeBaseRequest(
        reseller_id="r1", merchant_id="m1", name="kb", embedding_config=config
    )
    user = UserInfo(id="u1", username="admin", role=UserRole.ADMIN)
    with patch.object(handlers, "create_knowledge_base", AsyncMock()) as create:
        with pytest.raises(HTTPException) as err:
            await handlers.create_kb_handler(request, user)
    assert err.value.status_code == 400 and message in err.value.detail
    create.assert_not_called()


async def test_create_kb_accepts_aws_bedrock():
    from app.api.routers.breeze_buddy.knowledge_base import handlers

    request = CreateKnowledgeBaseRequest(
        reseller_id="r1",
        merchant_id="m1",
        name="kb",
        embedding_config=EmbeddingConfig(provider="aws_bedrock", model=MODEL),
    )
    user = UserInfo(id="u1", username="admin", role=UserRole.ADMIN)
    with patch.object(
        handlers, "create_knowledge_base", AsyncMock(return_value="kb-row")
    ) as create:
        assert await handlers.create_kb_handler(request, user) == "kb-row"
    stored = create.call_args.kwargs["embedding_config"]
    assert stored["provider"] == "aws_bedrock" and stored["model"] == MODEL
