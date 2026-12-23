"""Channel-agnostic webhook authentication & SMS security helpers."""
from __future__ import annotations

import hmac
import os
from typing import Any


def legacy_query_secret_allowed() -> bool:
    """Default is '0' (disabled) so webhook secrets are never exposed in URLs/proxy logs."""
    return os.getenv("ALLOW_LEGACY_QUERY_SECRET", "0").strip().lower() in ("1", "true", "on", "yes")


def extract_webhook_secret(headers: dict[str, str], qparams: dict[str, list[str]]) -> tuple[str, bool]:
    """Return (secret, used_legacy_query). Header/Bearer always takes priority."""
    low_headers = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    auth = (low_headers.get("authorization") or "").strip()
    bearer = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    hdr_secret = (
        (low_headers.get("x-webhook-secret") or "").strip()
        or (low_headers.get("x-sms-secret") or "").strip()
        or bearer
    )
    if hdr_secret:
        return hdr_secret, False
    if legacy_query_secret_allowed():
        q_list = (qparams or {}).get("secret") or []
        q_sec = str(q_list[0]).strip() if q_list else ""
        if q_sec:
            return q_sec, True
    return "", False


def verify_webhook_secret(expected_secret: str | None, provided_secret: str | None) -> bool:
    exp = (expected_secret or "").strip()
    prov = (provided_secret or "").strip()
    if not exp or not prov:
        return False
    return hmac.compare_digest(prov.encode("utf-8"), exp.encode("utf-8"))


def summarize_webhook_auth_decision(
    expected_secret: str | None,
    headers: dict[str, str],
    qparams: dict[str, list[str]],
) -> dict[str, Any]:
    provided, via_query = extract_webhook_secret(headers, qparams)
    authorized = verify_webhook_secret(expected_secret, provided)
    return {
        "authorized": authorized,
        "via_legacy_query": via_query,
    }
