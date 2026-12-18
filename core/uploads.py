"""
Server-side validation and safe handling of donor uploads.

Validation never trusts the browser: the extension, the declared MIME type, the size AND
the real file content (magic bytes + a Pillow decode for images) must all agree.
Stored file names are random - the visitor's file name is never used.
"""
import io
import uuid

from django.conf import settings
from django.core.exceptions import ValidationError

from .translations import tr

PHOTO_TYPES = {  # ext -> (canonical ext, mime)
    'jpg': ('jpg', 'image/jpeg'), 'jpeg': ('jpg', 'image/jpeg'),
    'png': ('png', 'image/png'), 'webp': ('webp', 'image/webp'),
}
ID_TYPES = {
    'jpg': ('jpg', 'image/jpeg'), 'jpeg': ('jpg', 'image/jpeg'),
    'png': ('png', 'image/png'), 'pdf': ('pdf', 'application/pdf'),
}

# Browsers sometimes send image/jpg or application/octet-stream; accept only these claims.
ACCEPTED_MIME = {
    'jpg': {'image/jpeg', 'image/jpg', 'image/pjpeg'},
    'png': {'image/png', 'image/x-png'},
    'webp': {'image/webp'},
    'pdf': {'application/pdf'},
}

PHOTO_ACCEPT_ATTR = '.jpg,.jpeg,.png,.webp,image/jpeg,image/png,image/webp'
ID_ACCEPT_ATTR = '.pdf,.jpg,.jpeg,.png,application/pdf,image/jpeg,image/png'
PHOTO_MAX_SIDE = 1024          # photos are downscaled; keeps storage and bandwidth small
MAX_IMAGE_PIXELS = 40_000_000  # reject decompression bombs before decoding


class CleanUpload:
    """A validated upload ready to store."""
    def __init__(self, data, ext, content_type):
        self.data = data
        self.ext = ext
        self.content_type = content_type


def sniff_kind(head):
    """Identify the real file type from its first bytes."""
    if head.startswith(b'\xff\xd8\xff'):
        return 'jpg'
    if head.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'png'
    if len(head) >= 12 and head[:4] == b'RIFF' and head[8:12] == b'WEBP':
        return 'webp'
    if head.startswith(b'%PDF-'):
        return 'pdf'
    return None


def _mb(n):
    return f'{n / (1024 * 1024):g}'


def _read_and_check(upload, allowed, max_bytes):
    name = (getattr(upload, 'name', '') or '').rsplit('/', 1)[-1].rsplit('\\', 1)[-1]
    ext = name.rsplit('.', 1)[-1].lower() if '.' in name else ''
    if ext not in allowed:
        raise ValidationError(tr('Unsupported file type. Allowed formats:') + ' '
                              + ', '.join(sorted({e.upper() for e in allowed if e != 'jpeg'})) + '.')
    canonical = allowed[ext][0]

    size = getattr(upload, 'size', None)
    if size is not None and size > max_bytes:
        raise ValidationError(tr('File is too large. Maximum size is') + f' {_mb(max_bytes)} MB.')
    if size == 0:
        raise ValidationError(tr('The selected file is empty.'))

    declared = (getattr(upload, 'content_type', '') or '').split(';')[0].strip().lower()
    if declared and declared != 'application/octet-stream' and declared not in ACCEPTED_MIME[canonical]:
        raise ValidationError(tr('The file type does not match its extension.'))

    upload.seek(0)
    data = upload.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValidationError(tr('File is too large. Maximum size is') + f' {_mb(max_bytes)} MB.')
    real = sniff_kind(data[:16])
    if real != canonical:
        raise ValidationError(tr('The file content does not match its type. Please upload a genuine file.'))
    return data, canonical


def _decode_image(data):
    """Open with Pillow; reject corrupt files and decompression bombs."""
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    try:
        probe = Image.open(io.BytesIO(data))
        probe.verify()                       # structural check
        img = Image.open(io.BytesIO(data))   # verify() invalidates the object, re-open
        img.load()
        return img
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise ValidationError(tr('The image is too large in dimensions.')) from None
    except Exception:  # noqa: BLE001 - Pillow raises many types for corrupt input
        raise ValidationError(tr('This image file is damaged or not a valid image.')) from None


def validate_profile_photo(upload):
    """Validate, strip metadata (EXIF/GPS), downscale and re-encode a profile photo."""
    data, ext = _read_and_check(upload, PHOTO_TYPES, settings.PROFILE_PHOTO_MAX_BYTES)
    from PIL import Image, ImageOps
    img = _decode_image(data)
    img = ImageOps.exif_transpose(img)
    img.thumbnail((PHOTO_MAX_SIDE, PHOTO_MAX_SIDE))
    out = io.BytesIO()
    if ext == 'jpg':
        if img.mode not in ('RGB', 'L'):
            img = img.convert('RGB')
        img.save(out, 'JPEG', quality=85, optimize=True)
        mime = 'image/jpeg'
    elif ext == 'png':
        img.save(out, 'PNG', optimize=True)
        mime = 'image/png'
    else:
        img.save(out, 'WEBP', quality=85)
        mime = 'image/webp'
    return CleanUpload(out.getvalue(), ext, mime)


def validate_id_proof(upload):
    """Validate an ID document. Images are decode-checked; PDFs are structurally verified;
    original bytes are kept unchanged so OCR and legibility remain intact."""
    data, ext = _read_and_check(upload, ID_TYPES, settings.ID_PROOF_MAX_BYTES)
    if ext == 'pdf':
        try:
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(data))
            if len(reader.pages) < 1:
                raise ValueError('Empty PDF')
        except Exception:  # noqa: BLE001
            raise ValidationError(tr('This PDF document is damaged or unreadable.')) from None
    else:
        _decode_image(data)
    mime = {'jpg': 'image/jpeg', 'png': 'image/png', 'pdf': 'application/pdf'}[ext]
    return CleanUpload(data, ext, mime)


def new_storage_path(folder, donor_id, ext):
    """Random, collision-free, traversal-proof path: profile-photos/donor-7/<uuid>.jpg"""
    return f'{folder}/donor-{int(donor_id)}/{uuid.uuid4().hex}.{ext}'
