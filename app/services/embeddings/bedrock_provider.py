"""
AWS Bedrock embeddings provider — the platform default (Titan Text
Embeddings V2 on ``bedrock-runtime``, ap-south-1 by default).

Titan V2 offers only 256/512/1024 dims, so we request 1024 and cut to 768
with ``truncate_and_normalize`` (benchmarked: no retrieval loss). Titan
embeds one text per request, so a batch is parallel requests under a cap.
``input_type`` only decides retries: documents retry throttling/transient
errors, queries never (they sit on a latency budget and fail open).

Auth: the pod's AWS credential chain (workload identity / OIDC, SigV4) by
default; ``KB_BEDROCK_API_KEY`` set = that Bedrock API key as a bearer token,
the same mechanism as the Luna LLM (``app/ai/voice/llm/bedrock.py``).
Setup, rules and moving legacy Azure KBs: ``docs/KB_EMBEDDINGS.md``.
"""

import asyncio
import hashlib
import json
from typing import Any, Dict, List, Optional, Tuple

import aioboto3
from botocore.config import Config
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    ConnectionError as BotoConnectionError,
    HTTPClientError,
    NoCredentialsError,
)

from app.ai.voice.llm.bedrock import _api_key_session, _default_chain_session
from app.core.config.dynamic import KB_BEDROCK_API_KEY, KB_BEDROCK_REGION
from app.core.logger import logger
from app.services.embeddings.base import (
    EmbeddingProvider,
    InputType,
    truncate_and_normalize,
)

# Cohere v3 on Bedrock is fixed at 1024 dims and not trained for truncation.
SUPPORTED_MODELS = ("amazon.titan-embed-text-v2:0",)
_TITAN_DIMENSIONS = 1024
_MAX_CONCURRENCY = 8
_RETRY_STATUSES = {429, 500, 502, 503, 504}
_RETRY_CODES = {"ThrottlingException", "ServiceUnavailableException"}
_DOCUMENT_ATTEMPTS = 4
_BACKOFF_SECONDS = 0.5

# The long-lived client, keyed by (region, auth fingerprint).
_client: Optional[Tuple[Tuple[str, str], Any]] = None
_client_lock = asyncio.Lock()


def _auth_id(api_key: str) -> str:
    """Client cache key part: a key fingerprint, never the key."""
    if not api_key:
        return "credential_chain"
    return "api_key:" + hashlib.sha256(api_key.encode()).hexdigest()[:12]


def _session_for(api_key: str) -> aioboto3.Session:
    """The LLM's sessions: a private bearer session per key, else the process's
    shared default-chain session (credentials resolved once, with the LLM's)."""
    return _api_key_session(api_key) if api_key else _default_chain_session()


def _client_config(api_key: str) -> Config:
    """Retries are ours (per input_type), so botocore makes one attempt."""
    config = Config(
        connect_timeout=5,
        read_timeout=30,
        retries={"max_attempts": 1, "mode": "standard"},
        max_pool_connections=_MAX_CONCURRENCY * 2,
    )
    if api_key:
        config = config.merge(Config(signature_version="bearer"))
    return config


async def _get_client(region: str, api_key: str) -> Any:
    """The cached client; a rotated key or new region replaces it. The old one
    is not closed: in-flight embeds may still be using it."""
    global _client
    key = (region, _auth_id(api_key))
    async with _client_lock:
        if _client is None or _client[0] != key:
            client = _session_for(api_key).client(
                "bedrock-runtime", region_name=region, config=_client_config(api_key)
            )
            _client = (key, await client.__aenter__())
        return _client[1]


class BedrockEmbeddingProvider(EmbeddingProvider):
    provider_key = "aws_bedrock"

    def __init__(self, model: str = "amazon.titan-embed-text-v2:0"):
        """Unsupported models raise here, so a KB can't be created with one."""
        if model not in SUPPORTED_MODELS:
            raise ValueError(
                f"Unsupported aws_bedrock embedding model '{model}'. "
                f"Supported: {list(SUPPORTED_MODELS)}"
            )
        self.model = model

    async def embed(
        self, texts: List[str], input_type: InputType = "document"
    ) -> List[List[float]]:
        """768-dim unit vectors in input order. Raises ValueError (no
        credentials / region) or RuntimeError (failed request)."""
        if not texts:
            return []
        region = await KB_BEDROCK_REGION()
        if not region:
            raise ValueError("KB_BEDROCK_REGION is not configured")
        client = await _get_client(region, await KB_BEDROCK_API_KEY())
        attempts = _DOCUMENT_ATTEMPTS if input_type == "document" else 1
        semaphore = asyncio.Semaphore(_MAX_CONCURRENCY)

        async def one(text: str) -> List[float]:
            body = {
                "inputText": text,
                "dimensions": _TITAN_DIMENSIONS,
                "normalize": True,
            }
            async with semaphore:
                data = await self._invoke(client, body, attempts)
            return truncate_and_normalize(data["embedding"])

        return list(await asyncio.gather(*(one(text) for text in texts)))

    async def _invoke(
        self, client: Any, body: Dict[str, Any], attempts: int
    ) -> Dict[str, Any]:
        """One InvokeModel call, retrying throttling / 5xx / transport errors."""
        for attempt in range(1, attempts + 1):
            try:
                response = await client.invoke_model(
                    modelId=self.model,
                    body=json.dumps(body),
                    contentType="application/json",
                    accept="application/json",
                )
                return json.loads(await response["body"].read())
            except NoCredentialsError as exc:
                raise ValueError(
                    "No AWS credentials for aws_bedrock embeddings: configure "
                    "workload identity (OIDC) for the pod, or set KB_BEDROCK_API_KEY"
                ) from exc
            except ClientError as exc:
                status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
                code = exc.response.get("Error", {}).get("Code", "")
                retryable = status in _RETRY_STATUSES or code in _RETRY_CODES
                failure = f"status {status} ({code})"
            except BotoCoreError as exc:
                transport = (HTTPClientError, BotoConnectionError)
                retryable = isinstance(exc, transport)
                failure = f"{type(exc).__name__}: {exc}"
            if retryable and attempt < attempts:
                await asyncio.sleep(_BACKOFF_SECONDS * 2 ** (attempt - 1))
                continue
            logger.error(f"Bedrock embeddings failed: {failure} ({attempt}/{attempts})")
            raise RuntimeError(f"Bedrock embeddings request failed: {failure}")
        raise RuntimeError("unreachable")
