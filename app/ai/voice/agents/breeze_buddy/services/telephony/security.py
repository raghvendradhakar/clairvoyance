"""Telephony webhook and media socket checks (PT-02/05/12/23).

Plivo and Vobiz webhooks must carry a valid V3 signature. Media sockets must
carry the stream signature that the answer handler put in the stream URL.

Every check logs one "telephony_auth" line with result=ok or result=rejected
and a reason, so accepted and refused traffic can be counted in the logs.
"""

import base64
import hashlib
import hmac
import json
import time

from fastapi import HTTPException, Request, WebSocket
from plivo.utils import validate_v3_signature

from app.ai.voice.agents.breeze_buddy.accounts import AccountRefused
from app.ai.voice.agents.breeze_buddy.services.telephony.plivo.account import (
    lead_plivo_account,
)
from app.core.config.static import (
    APP_BASE_URL,
    JWT_SECRET_KEY,
    PLIVO_AUTH_TOKEN,
    VOBIZ_AUTH_TOKEN,
)
from app.core.logger import logger
from app.database.accessor import get_lead_by_call_id
from app.services.redis import get_redis_service

STREAM_SIGNATURE_TTL_SECONDS = 5 * 60
VOBIZ_NONCE_TTL_SECONDS = 24 * 60 * 60
PLIVO_CALL_ID_KEYS = (
    "CallUUID",
    "call_uuid",
    "call_sid",
    "CallSid",
    "customer_call_sid",
)


def _plivo_v3_ok(
    method: str, url: str, nonce: str, token: str, signature: str, params: dict
) -> bool:
    try:
        return bool(
            validate_v3_signature(method, url, nonce, token, signature, params or None)
        )
    except Exception:
        return False


async def validate_plivo_webhook(request: Request) -> None:
    """401 unless a Plivo webhook carries a valid X-Plivo-Signature-V3.

    V2 is not accepted: it signs only the URL path, so a replayed V2 header
    would authenticate any body. The URL is rebuilt from APP_BASE_URL because
    behind a load balancer request.url is an internal host.

    The environment's token is tried first. A call placed on a template's own
    Plivo account is signed with that account's token, so that token is tried
    next. The routes act on whichever call id key they read (CallUUID,
    call_uuid, call_sid, CallSid, customer_call_sid, or call_uuid inside a
    "response" JSON), so every call id in the request must name a lead whose
    own account signed it. An id with no lead is refused too: otherwise a
    template's own token could sign a request about another tenant's call, or
    answer a made-up inbound call to another tenant's number.
    """
    path = request.url.path
    url = APP_BASE_URL.rstrip("/") + path
    if request.url.query:
        url += f"?{request.url.query}"
    params = {k: v for k, v in (await request.form()).items() if isinstance(v, str)}
    signature = request.headers.get("X-Plivo-Signature-V3", "")
    nonce = request.headers.get("X-Plivo-Signature-V3-Nonce", "")
    method = request.method
    call_uuid = params.get("CallUUID") or request.query_params.get("CallUUID", "")
    log = f"telephony_auth provider=plivo route={path} call_uuid={call_uuid}"

    if not (signature and nonce):
        reason = "missing_signature"
    else:
        if PLIVO_AUTH_TOKEN and _plivo_v3_ok(
            method, url, nonce, PLIVO_AUTH_TOKEN, signature, params
        ):
            logger.info(f"{log} result=ok token=env")
            return

        call_ids = set()
        for key in PLIVO_CALL_ID_KEYS:
            call_ids.add(params.get(key, ""))
            call_ids.add(request.query_params.get(key, ""))
        try:
            response_call_id = json.loads(params.get("response", "")).get("call_uuid")
            call_ids.add(str(response_call_id or ""))
        except (ValueError, AttributeError):
            pass
        call_ids.discard("")

        signed_by_every_lead = bool(call_ids)
        for call_id in call_ids:
            lead = await get_lead_by_call_id(call_id)
            account = None
            if lead is not None:
                try:
                    account = await lead_plivo_account(lead)
                except AccountRefused:
                    account = None
            if (
                account is None
                or account.auth_token == PLIVO_AUTH_TOKEN
                or not _plivo_v3_ok(
                    method, url, nonce, account.auth_token, signature, params
                )
            ):
                signed_by_every_lead = False
        if signed_by_every_lead:
            logger.info(f"{log} result=ok token=lead_account")
            return
        reason = "bad_signature"

    if not PLIVO_AUTH_TOKEN:
        reason += " env_token=unset"
    logger.warning(f"{log} result=rejected reason={reason}")
    raise HTTPException(status_code=401, detail="Webhook signature verification failed")


async def validate_vobiz_webhook(request: Request) -> None:
    """401 unless a Vobiz webhook carries a valid, unused X-Vobiz-Signature-V3.

    V3 = base64(HMAC-SHA256(VOBIZ_AUTH_TOKEN, URL without query + "." + nonce)).
    It signs neither the query nor the body, so each nonce is accepted once
    (Redis SET NX, 24 h), as Vobiz advises. When Redis fails, the valid
    signature alone lets the request through and a warning is logged.
    """
    path = request.url.path
    url = APP_BASE_URL.rstrip("/") + path
    signature = request.headers.get("X-Vobiz-Signature-V3", "")
    nonce = request.headers.get("X-Vobiz-Signature-V3-Nonce", "")
    form = await request.form()
    call_uuid = form.get("CallUUID") or request.query_params.get("CallUUID", "")
    log = f"telephony_auth provider=vobiz route={path} call_uuid={call_uuid}"

    reason = ""
    if not VOBIZ_AUTH_TOKEN:
        reason = "env_token_unset"
    elif not (signature and nonce):
        reason = "missing_signature"
    else:
        digest = hmac.new(
            VOBIZ_AUTH_TOKEN.encode(), f"{url}.{nonce}".encode(), hashlib.sha256
        ).digest()
        if not hmac.compare_digest(base64.b64encode(digest), signature.encode()):
            reason = "bad_signature"
    if reason:
        logger.warning(f"{log} result=rejected reason={reason}")
        raise HTTPException(
            status_code=401, detail="Webhook signature verification failed"
        )

    try:
        client = await (await get_redis_service()).get_client()
        first_use = await client.set(
            f"telephony_nonce:vobiz:{nonce}", "1", nx=True, ex=VOBIZ_NONCE_TTL_SECONDS
        )
    except Exception as e:
        logger.warning(
            f"{log} result=ok nonce_check=skipped redis_error={type(e).__name__}"
        )
        return
    if not first_use:
        logger.warning(f"{log} result=rejected reason=replay")
        raise HTTPException(
            status_code=401, detail="Webhook signature verification failed"
        )
    logger.info(f"{log} result=ok")


async def reject_twilio_webhook(request: Request) -> None:
    """401 for every Twilio webhook: Twilio signatures are not checked."""
    logger.warning(
        f"telephony_auth provider=twilio route={request.url.path} "
        "result=rejected reason=twilio_unverified"
    )
    raise HTTPException(status_code=401, detail="Webhook signature verification failed")


WEBHOOK_VALIDATORS = {
    "plivo": validate_plivo_webhook,
    "vobiz": validate_vobiz_webhook,
    "twilio": reject_twilio_webhook,
}


def _stream_digest(
    provider: str,
    template_id: str,
    from_number: str,
    to_number: str,
    ivr_mode: str,
    call_uuid: str,
    expires_at: str,
) -> str:
    key = hmac.new(
        JWT_SECRET_KEY.encode(), b"telephony-stream-signature", hashlib.sha256
    ).digest()
    message = "|".join(
        [
            provider.lower(),
            template_id,
            from_number,
            to_number,
            ivr_mode,
            call_uuid,
            expires_at,
        ]
    )
    return hmac.new(key, message.encode(), hashlib.sha256).hexdigest()


def stream_signature(
    provider: str,
    template_id: str,
    from_number: str,
    to_number: str,
    ivr_mode: str,
    call_uuid: str,
) -> str:
    """The signature the answer handler puts in a stream URL: "<expiry>.<digest>".

    It signs the provider, the call and the stream URL's query values, so a
    socket can neither be opened without it nor point a signature at another
    template, caller or call. It does not sign the path: Smart Router's
    /ws/pod/<pod> prefix and the ingress fallback pod leave it valid.
    """
    expires_at = str(int(time.time()) + STREAM_SIGNATURE_TTL_SECONDS)
    digest = _stream_digest(
        provider, template_id, from_number, to_number, ivr_mode, call_uuid, expires_at
    )
    return f"{expires_at}.{digest}"


def validate_stream_signature(websocket: WebSocket, provider: str) -> bool:
    """True if a media socket's URL carries a valid, unexpired stream signature.

    The agent then checks that the stream's start event names the same call
    as the signed call_uuid.
    """
    query = websocket.query_params
    expires_at, _, digest = query.get("signature", "").partition(".")
    log = (
        f"telephony_auth provider={provider} route={websocket.url.path} "
        f"template_id={query.get('template_id', '')}"
    )

    reason = ""
    if not JWT_SECRET_KEY:
        reason = "key_unset"
    elif not (expires_at.isascii() and expires_at.isdigit() and digest):
        reason = "missing_signature"
    elif int(expires_at) < time.time():
        reason = "expired"
    else:
        expected = _stream_digest(
            provider,
            query.get("template_id", ""),
            query.get("from_number", ""),
            query.get("to_number", ""),
            query.get("ivr_mode", ""),
            query.get("call_uuid", ""),
            expires_at,
        )
        if not hmac.compare_digest(expected.encode(), digest.encode()):
            reason = "bad_signature"
    if reason:
        logger.warning(f"{log} result=rejected reason={reason}")
        return False
    logger.info(f"{log} result=ok")
    return True
