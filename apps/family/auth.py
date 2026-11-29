"""
Authentication for TrackMate / VizagMove family sharing.

1. The client proves a phone number with an OTP (Firebase phone auth while testing;
   a DLT SMS provider later) and sends us the resulting ID token.
2. verify_phone_token() turns it into a verified E.164 phone number.
3. We issue our own short-lived access token + rotating refresh token (HS256 JWT),
   matching the TrackMate dashboard's API contract.
"""
from __future__ import annotations

import re
import secrets
import time
from datetime import timedelta

import jwt
import requests
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone
from rest_framework import authentication, exceptions, permissions

from apps.family.models import Account, RefreshToken

ISSUER = "whereisit"
FIREBASE_CERTS_URL = "https://www.googleapis.com/robot/v1/metadata/x509/securetoken@system.gserviceaccount.com"
PHONE_RE = re.compile(r"^\+\d{8,15}$")


def cfg(key):
    return settings.TRACKMATE[key]


# ---------------------------------------------------------------------------
# Phone numbers
# ---------------------------------------------------------------------------
def normalize_phone(raw) -> str | None:
    """'98765 43210' / '098765-43210' / '+91 98765 43210' -> '+919876543210'. None if invalid."""
    text = str(raw or "").strip()
    has_plus = text.startswith("+")
    digits = re.sub(r"\D", "", text)
    country = cfg("DEFAULT_COUNTRY_CODE")
    if has_plus:
        phone = "+" + digits
    elif len(digits) == 10:
        phone = country + digits
    elif len(digits) == 11 and digits.startswith("0"):
        phone = country + digits[1:]
    elif digits.startswith(country.lstrip("+")) and len(digits) == len(country) - 1 + 10:
        phone = "+" + digits
    else:
        return None
    return phone if PHONE_RE.match(phone) else None


# ---------------------------------------------------------------------------
# Phone OTP verification (pluggable)
# ---------------------------------------------------------------------------
class PhoneAuthError(Exception):
    pass


def _firebase_public_keys() -> dict:
    keys = cache.get("trackmate:firebase-certs")
    if keys:
        return keys
    resp = requests.get(FIREBASE_CERTS_URL, timeout=5)
    resp.raise_for_status()
    keys = resp.json()
    max_age = 3600
    match = re.search(r"max-age=(\d+)", resp.headers.get("Cache-Control", ""))
    if match:
        max_age = int(match.group(1))
    cache.set("trackmate:firebase-certs", keys, max_age)
    return keys


def _verify_firebase(id_token: str) -> str:
    from cryptography.x509 import load_pem_x509_certificate

    project = cfg("FIREBASE_PROJECT_ID")
    if not project:
        raise PhoneAuthError("Phone login is not configured (FIREBASE_PROJECT_ID missing).")
    try:
        kid = jwt.get_unverified_header(id_token).get("kid")
        cert = _firebase_public_keys().get(kid)
        if not cert:
            raise PhoneAuthError("Unknown signing key.")
        public_key = load_pem_x509_certificate(cert.encode()).public_key()
        claims = jwt.decode(
            id_token, public_key, algorithms=["RS256"], audience=project,
            issuer=f"https://securetoken.google.com/{project}", options={"require": ["exp", "iat", "sub"]},
        )
    except PhoneAuthError:
        raise
    except (jwt.PyJWTError, ValueError, requests.RequestException) as exc:
        raise PhoneAuthError("Phone verification failed. Please try again.") from exc
    if not claims.get("sub") or claims.get("auth_time", 0) > time.time() + 60:
        raise PhoneAuthError("Phone verification failed. Please try again.")
    phone = normalize_phone(claims.get("phone_number"))
    if not phone:
        raise PhoneAuthError("This login has no verified phone number.")
    return phone


def _verify_dev(token: str) -> str:
    """Local development only: 'dev:+919999900001' counts as verified."""
    if not (settings.DEBUG or settings.TRACKMATE.get("DEV_AUTH_ALLOWED")):
        raise PhoneAuthError("Development phone login is disabled.")
    if not token.startswith("dev:"):
        raise PhoneAuthError("Development tokens look like dev:+919999900001.")
    phone = normalize_phone(token[4:])
    if not phone:
        raise PhoneAuthError("Invalid phone number.")
    return phone


def verify_phone_token(token: str) -> str:
    backend = cfg("PHONE_AUTH_BACKEND")
    if backend == "firebase":
        return _verify_firebase(token)
    if backend == "dev":
        return _verify_dev(token)
    raise PhoneAuthError(f"Unknown phone auth backend: {backend}")


# ---------------------------------------------------------------------------
# Our tokens
# ---------------------------------------------------------------------------
def _encode(account: Account, typ: str, lifetime: timedelta, jti: str | None = None) -> tuple[str, str]:
    now = timezone.now()
    jti = jti or secrets.token_hex(16)
    payload = {"iss": ISSUER, "sub": str(account.pk), "typ": typ, "jti": jti, "iat": now, "exp": now + lifetime}
    return jwt.encode(payload, settings.SECRET_KEY, algorithm="HS256"), jti


def issue_tokens(account: Account) -> dict:
    access, _ = _encode(account, "access", timedelta(minutes=cfg("ACCESS_TOKEN_MINUTES")))
    lifetime = timedelta(days=cfg("REFRESH_TOKEN_DAYS"))
    refresh, jti = _encode(account, "refresh", lifetime)
    RefreshToken.objects.create(jti=jti, account=account, expires_at=timezone.now() + lifetime)
    return {"accessToken": access, "refreshToken": refresh}


def _decode(token: str, typ: str) -> dict:
    try:
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=["HS256"], issuer=ISSUER,
                             options={"require": ["exp", "sub", "jti"]})
    except jwt.PyJWTError as exc:
        raise exceptions.AuthenticationFailed("Session expired. Please sign in again.") from exc
    if payload.get("typ") != typ:
        raise exceptions.AuthenticationFailed("Wrong token type.")
    return payload


def rotate_refresh_token(token: str) -> dict:
    payload = _decode(token, "refresh")
    record = RefreshToken.objects.select_related("account").filter(jti=payload["jti"], revoked_at=None).first()
    if record is None or record.expires_at <= timezone.now():
        raise exceptions.AuthenticationFailed("Session expired. Please sign in again.")
    record.revoked_at = timezone.now()
    record.save(update_fields=["revoked_at"])
    return issue_tokens(record.account)


def revoke_refresh_token(token: str) -> None:
    try:
        payload = _decode(token, "refresh")
    except exceptions.AuthenticationFailed:
        return
    RefreshToken.objects.filter(jti=payload["jti"], revoked_at=None).update(revoked_at=timezone.now())


class AccountJWTAuthentication(authentication.BaseAuthentication):
    """Authorization: Bearer <accessToken>  ->  request.user = Account"""

    def authenticate(self, request):
        header = authentication.get_authorization_header(request).decode("latin1")
        if not header.lower().startswith("bearer "):
            return None
        payload = _decode(header[7:].strip(), "access")
        account = Account.objects.filter(pk=payload["sub"]).first()
        if account is None:
            raise exceptions.AuthenticationFailed("Account not found.")
        return account, payload

    def authenticate_header(self, request):
        return "Bearer"  # makes DRF answer 401 (not 403) so clients refresh


class PublicBearerAuthentication(authentication.BaseAuthentication):
    """For login/refresh endpoints: authenticates nobody, but makes DRF answer 401 instead of 403."""

    def authenticate(self, request):
        return None

    def authenticate_header(self, request):
        return "Bearer"


class IsAccount(permissions.BasePermission):
    def has_permission(self, request, view):
        return isinstance(request.user, Account)
