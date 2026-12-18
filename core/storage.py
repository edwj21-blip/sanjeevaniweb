"""
Private file storage for donor uploads.

Two interchangeable backends:

* SupabaseStorage  - production. Talks to the Supabase Storage REST API from the
                     SERVER ONLY, authenticating with the service-role key.
* LocalPrivateStorage - development only (UPLOADS_BACKEND=local). Writes to a folder
                     outside MEDIA_ROOT that is never served directly.

Neither backend ever returns a public URL. Files are shown to authorised users by
core.views (owner / permitted staff) through a short-lived signed URL (Supabase) or by
streaming the bytes after the permission check (local).

Nothing in here raises anything except StorageError, and error messages never contain
credentials.
"""
import logging
import re
from pathlib import Path
from urllib.parse import quote

from django.conf import settings

logger = logging.getLogger(__name__)

# <folder>/<donor-id>/<32 hex chars>.<ext>  - the ONLY shape of path we ever read or write.
SAFE_PATH_RE = re.compile(r'^(profile-photos|id-proofs)/donor-\d+/[0-9a-f]{32}\.(jpg|png|webp|pdf)$')


class StorageError(Exception):
    """Upload/delete/sign failed. Message is safe to log (no secrets)."""


def is_safe_path(path):
    return bool(path) and bool(SAFE_PATH_RE.match(path))


def _require_safe(path):
    if not is_safe_path(path):
        raise StorageError('Refusing to use an unexpected storage path.')


class SupabaseStorage:
    supports_signed_urls = True

    def __init__(self, url, key, bucket, timeout=15):
        self.base = f'{url.rstrip("/")}/storage/v1'
        self.bucket = bucket
        self.timeout = timeout
        self._headers = {'Authorization': f'Bearer {key}', 'apikey': key}

    # -- helpers ------------------------------------------------------------------
    def _object_url(self, path):
        return f'{self.base}/object/{quote(self.bucket)}/{quote(path)}'

    def _request(self, method, url, **kwargs):
        import requests
        try:
            resp = requests.request(method, url, headers={**self._headers, **kwargs.pop('headers', {})},
                                    timeout=self.timeout, **kwargs)
        except requests.RequestException as exc:
            # Do not include the exception text: it can echo URLs. Class name is enough.
            logger.warning('Supabase Storage network error: %s', type(exc).__name__)
            raise StorageError('Could not reach the file storage service.') from None
        return resp

    # -- API ----------------------------------------------------------------------
    def upload(self, path, data, content_type):
        _require_safe(path)
        resp = self._request('POST', self._object_url(path), data=data,
                             headers={'Content-Type': content_type, 'x-upsert': 'false',
                                      'Cache-Control': 'private, max-age=0'})
        if resp.status_code not in (200, 201):
            logger.warning('Supabase upload failed: HTTP %s', resp.status_code)
            raise StorageError('The file storage service rejected the upload.')
        return path

    def delete(self, path):
        _require_safe(path)
        resp = self._request('DELETE', self._object_url(path))
        # 200 = deleted, 404 = already gone (fine)
        if resp.status_code not in (200, 204, 404):
            logger.warning('Supabase delete failed: HTTP %s', resp.status_code)
            raise StorageError('Could not delete the stored file.')

    def signed_url(self, path, expires_in=None):
        _require_safe(path)
        ttl = int(expires_in or settings.SIGNED_URL_TTL_SECONDS)
        resp = self._request('POST', f'{self.base}/object/sign/{quote(self.bucket)}/{quote(path)}',
                             json={'expiresIn': ttl})
        if resp.status_code != 200:
            logger.warning('Supabase sign failed: HTTP %s', resp.status_code)
            raise StorageError('Could not create a secure link to the file.')
        try:
            signed = resp.json()['signedURL']
        except (ValueError, KeyError):
            raise StorageError('Unexpected response from the file storage service.') from None
        if signed.startswith('http'):
            return signed
        if not signed.startswith('/'):
            signed = '/' + signed
        return f'{self.base}{signed}'

    def ensure_bucket(self, file_size_limit, allowed_mime_types):
        """Create the PRIVATE bucket if missing. Returns 'created' or 'exists'."""
        resp = self._request('GET', f'{self.base}/bucket/{quote(self.bucket)}')
        if resp.status_code == 200:
            return 'exists'
        resp = self._request('POST', f'{self.base}/bucket', json={
            'id': self.bucket, 'name': self.bucket, 'public': False,
            'file_size_limit': file_size_limit, 'allowed_mime_types': allowed_mime_types,
        })
        if resp.status_code in (200, 201):
            return 'created'
        if resp.status_code == 409:
            return 'exists'
        raise StorageError(f'Could not create bucket (HTTP {resp.status_code}).')


class LocalPrivateStorage:
    """Development-only stand-in. Same interface, files on local disk, never public."""
    supports_signed_urls = False

    def __init__(self, root):
        self.root = Path(root)

    def _full(self, path):
        _require_safe(path)
        full = (self.root / path).resolve()
        if self.root.resolve() not in full.parents:
            raise StorageError('Refusing to use an unexpected storage path.')
        return full

    def upload(self, path, data, content_type):
        full = self._full(path)
        full.parent.mkdir(parents=True, exist_ok=True)
        if full.exists():
            raise StorageError('File already exists.')
        try:
            full.write_bytes(data)
        except OSError:
            raise StorageError('Could not save the file.') from None
        return path

    def delete(self, path):
        full = self._full(path)
        try:
            full.unlink(missing_ok=True)
        except OSError:
            raise StorageError('Could not delete the stored file.') from None

    def read(self, path):
        full = self._full(path)
        try:
            return full.read_bytes()
        except OSError:
            raise StorageError('File not found.') from None

    def signed_url(self, path, expires_in=None):  # pragma: no cover - never used
        raise StorageError('Local storage has no signed URLs.')


def get_storage():
    """Return the configured backend, or None when uploads are not configured."""
    backend = getattr(settings, 'UPLOADS_BACKEND', 'supabase')
    if backend == 'local':
        if not settings.DEBUG:
            logger.error('UPLOADS_BACKEND=local is for development only; refusing in production.')
            return None
        return LocalPrivateStorage(settings.LOCAL_PRIVATE_UPLOAD_ROOT)
    if settings.SUPABASE_URL and settings.SUPABASE_SERVICE_ROLE_KEY:
        return SupabaseStorage(
            settings.SUPABASE_URL, settings.SUPABASE_SERVICE_ROLE_KEY,
            settings.SUPABASE_STORAGE_BUCKET, settings.SUPABASE_REQUEST_TIMEOUT,
        )
    return None
