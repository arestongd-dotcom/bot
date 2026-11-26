from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from urllib.parse import quote

import httpx

from bot.config import settings

log = logging.getLogger(__name__)

API_BASE = "https://rollypay.io/api/v1"
TIMEOUT = 20.0


class RollyPayError(Exception):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class CreatedPayment:
    payment_id: str
    order_id: str
    status: str
    pay_url: str
    token: str
    amount: str
    expires_at: str | None
    method: str | None = None


def enabled() -> bool:
    return bool(
        settings.rollypay_api_key.strip()
        and settings.rollypay_signing_secret.strip()
    )


def _headers() -> dict[str, str]:
    return {
        "X-API-Key": settings.rollypay_api_key.strip(),
        "X-Nonce": secrets.token_urlsafe(24),
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


async def _request(
    method: str, path: str, payload: dict[str, Any] | None = None
) -> dict[str, Any]:
    if not settings.rollypay_api_key.strip():
        raise RollyPayError("api key is not configured")

    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            response = await client.request(
                method,
                f"{API_BASE}{path}",
                headers=_headers(),
                json=payload,
            )
    except httpx.HTTPError as exc:
        raise RollyPayError("rollypay_unreachable") from exc

    try:
        data = response.json()
    except ValueError:
        data = {}

    if response.status_code >= 400:
        message = ""
        if isinstance(data, dict):
            message = str(data.get("error") or data.get("message") or "")
        raise RollyPayError(
            message or f"http_{response.status_code}", response.status_code
        )
    if not isinstance(data, dict):
        raise RollyPayError("bad_response", response.status_code)
    return data


def _parse_created(
    data: dict[str, Any], fallback_method: str | None = None
) -> CreatedPayment:
    payment_id = str(data.get("payment_id") or "")
    pay_url = str(data.get("pay_url") or "")
    if not payment_id or not pay_url:
        raise RollyPayError("bad_response")
    method = str(data.get("payment_method") or "") or fallback_method
    if method == "_custom":
        method = None
    return CreatedPayment(
        payment_id=payment_id,
        order_id=str(data.get("order_id") or ""),
        status=str(data.get("status") or "created"),
        pay_url=pay_url,
        token=str(data.get("token") or ""),
        amount=str(data.get("amount") or ""),
        expires_at=str(data.get("expires_at") or "") or None,
        method=method,
    )


def _is_method_error(exc: RollyPayError) -> bool:
    if exc.status != 400:
        return False
    text = str(exc).lower()
    if "amount" in text or "сумм" in text or "мала" in text:
        return False
    return any(
        word in text
        for word in (
            "method",
            "способ",
            "unknown",
            "invalid",
            "unsupported",
        )
    )


async def create_payment(
    *,
    amount: Decimal,
    order_id: str,
    description: str = "",
    method: str | None = None,
    customer_id: str | None = None,
    metadata: dict[str, Any] | None = None,
    test: bool | None = None,
) -> CreatedPayment:
    payload: dict[str, Any] = {
        "amount": f"{Decimal(amount):.2f}",
        "payment_currency": "RUB",
        "order_id": order_id,
    }
    if method:
        payload["payment_method"] = method
    if settings.rollypay_terminal_id.strip():
        payload["terminal_id"] = settings.rollypay_terminal_id.strip()
    if description:
        payload["description"] = description
    if customer_id:
        payload["customer_id"] = customer_id
    if metadata:
        payload["metadata"] = metadata

    redirect = f"https://t.me/{settings.bot_username.lstrip('@')}"
    payload["success_redirect_url"] = settings.rollypay_success_url or redirect
    payload["fail_redirect_url"] = settings.rollypay_fail_url or redirect
    if test is True or (test is None and settings.rollypay_test_mode):
        payload["test"] = True

    used_method = method
    try:
        data = await _request("POST", "/payments", payload)
    except RollyPayError as exc:
        if method and _is_method_error(exc):
            log.warning(
                "RollyPay: способ %s не принят, создаю платёж без него",
                method,
            )
            payload.pop("payment_method", None)
            data = await _request("POST", "/payments", payload)
            used_method = None
        else:
            raise
    return _parse_created(data, used_method)


async def fetch_payment(payment_id: str) -> dict[str, Any]:
    return await _request(
        "GET", f"/payments/{quote(payment_id, safe='')}"
    )


async def configure_callback(callback_url: str) -> dict[str, Any]:
    terminal_id = settings.rollypay_terminal_id.strip()
    if not terminal_id:
        raise RollyPayError("terminal id is not configured")
    return await _request(
        "PUT",
        f"/terminals/{quote(terminal_id, safe='')}",
        {"callback_url": callback_url},
    )


def verify_signature(timestamp: str, body: bytes, signature: str) -> bool:
    secret = settings.rollypay_signing_secret.strip()
    if not secret or not timestamp or not signature:
        return False
    message = timestamp.encode("utf-8") + b"." + body
    expected = hmac.new(
        secret.encode("utf-8"), message, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, signature.strip())
