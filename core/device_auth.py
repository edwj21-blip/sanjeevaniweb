"""
Cookie-based Same-Device Recognition for registered donors.

Security model:
- Issues a cryptographically random 32-byte URL-safe token (`secrets.token_urlsafe(32)`).
- Stores ONLY its SHA-256 hex digest in the database (`DeviceToken.token_hash`).
- Stores the cookie with HttpOnly=True, SameSite='Lax', and Secure=(not DEBUG).
- Never uses device fingerprinting, localStorage, or sessionStorage.
- Shared-device disclosure: anyone using the same browser profile on a shared device
  inherits device recognition until revoked or cookies are cleared. It is not
  equivalent to OTP or password authentication.
"""
import hashlib
import secrets
from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from .models import DeviceToken


def hash_device_token(raw_token):
    return hashlib.sha256((raw_token or '').encode('utf-8')).hexdigest()


def _device_label_from_request(request):
    ua = (request.META.get('HTTP_USER_AGENT') or '').strip()
    if not ua:
        return 'Browser'
    # Coarse browser family label only (no fingerprinting)
    for token in ('Edg', 'Chrome', 'Firefox', 'Safari', 'Android', 'iPhone', 'Windows', 'Linux'):
        if token in ua:
            return f'{token} browser'[:120]
    return 'Browser'


def issue_device_cookie(response, donor, request):
    """Create a fresh DeviceToken hash in DB and set the HttpOnly cookie on `response`."""
    raw = secrets.token_urlsafe(32)
    DeviceToken.objects.create(
        donor=donor,
        token_hash=hash_device_token(raw),
        device_label=_device_label_from_request(request),
        last_used_at=timezone.now(),
    )
    response.set_cookie(
        settings.DEVICE_TOKEN_COOKIE_NAME,
        raw,
        max_age=settings.DEVICE_TOKEN_MAX_AGE,
        httponly=True,
        samesite='Lax',
        secure=(not settings.DEBUG) or request.is_secure(),
        path='/',
    )
    return response


def get_recognized_device_token(request):
    """Return active non-revoked DeviceToken matching the request cookie, or None."""
    raw = request.COOKIES.get(settings.DEVICE_TOKEN_COOKIE_NAME)
    if not raw or len(raw) < 20:
        return None
    token_hash = hash_device_token(raw)
    tok = (
        DeviceToken.objects
        .select_related('donor', 'donor__user')
        .filter(
            token_hash=token_hash,
            is_revoked=False,
            donor__is_active=True,
            donor__verification_status__in=('MATCHED', 'NOT_CHECKED'),
        )
        .first()
    )
    if tok:
        now = timezone.now()
        if not tok.last_used_at or (now - tok.last_used_at) > timedelta(minutes=5):
            DeviceToken.objects.filter(pk=tok.pk).update(last_used_at=now)
            tok.last_used_at = now
    return tok


def get_recognized_donor(request):
    tok = get_recognized_device_token(request)
    return tok.donor if tok else None


def revoke_device_cookie(request, response):
    """Revoke the current cookie's DeviceToken (if present) and delete the cookie."""
    raw = request.COOKIES.get(settings.DEVICE_TOKEN_COOKIE_NAME)
    if raw:
        DeviceToken.objects.filter(
            token_hash=hash_device_token(raw),
            is_revoked=False,
        ).update(is_revoked=True, revoked_at=timezone.now())
    response.delete_cookie(settings.DEVICE_TOKEN_COOKIE_NAME, path='/')
    return response
