"""
Store, replace and remove a donor's profile photo / ID proof.

Order of operations is chosen so that a failure can never leave a donor pointing at a
missing file, nor leave a private document behind unreferenced:

  replace:  upload NEW  ->  save its path in the database  ->  delete OLD
            (if the database step fails the NEW file is deleted again)
  remove:   delete the stored file  ->  clear the path in the database
            (if the delete fails the path is kept so the donor can retry)

Nothing in this module raises: callers get a result they can turn into messages.
"""
import logging

from django.utils import timezone

from .models import DonorProfile
from .storage import StorageError, get_storage, is_safe_path
from .uploads import new_storage_path

logger = logging.getLogger(__name__)

KINDS = {
    'photo': {'folder': 'profile-photos', 'path': 'profile_photo_path'},
    'id': {'folder': 'id-proofs', 'path': 'id_proof_path'},
}


def storage_available():
    return get_storage() is not None


def _delete_quietly(storage, path):
    """Best-effort delete of a file we no longer reference. Never raises."""
    if not path or not is_safe_path(path):
        return False
    try:
        storage.delete(path)
        return True
    except StorageError:
        logger.warning('Orphaned upload could not be deleted: %s', path)
        return False


def store_file(donor, kind, clean):
    """Upload `clean` (core.uploads.CleanUpload) and point the donor at it. Returns True/False."""
    storage = get_storage()
    if storage is None:
        return False
    spec = KINDS[kind]
    old_path = getattr(donor, spec['path'])
    new_path = new_storage_path(spec['folder'], donor.pk, clean.ext)
    try:
        storage.upload(new_path, clean.data, clean.content_type)
    except StorageError:
        return False

    updates = {spec['path']: new_path, 'updated_at': timezone.now()}
    if kind == 'id':
        updates.update(id_proof_content_type=clean.content_type, id_proof_uploaded_at=timezone.now())
    try:
        DonorProfile.objects.filter(pk=donor.pk).update(**updates)
    except Exception:  # noqa: BLE001 - DB hiccup: do not leave the new file behind
        logger.exception('Saving the upload path failed')
        _delete_quietly(storage, new_path)
        return False

    for field, value in updates.items():
        setattr(donor, field, value)
    if old_path and old_path != new_path:
        _delete_quietly(storage, old_path)
    return True


def remove_file(donor, kind):
    """Delete the stored file and clear the reference. Returns True/False."""
    spec = KINDS[kind]
    path = getattr(donor, spec['path'])
    if not path:
        return True
    storage = get_storage()
    if storage is None:
        return False
    if is_safe_path(path):
        try:
            storage.delete(path)
        except StorageError:
            return False
    updates = {spec['path']: '', 'updated_at': timezone.now()}
    if kind == 'id':
        updates.update(id_proof_content_type='', id_proof_uploaded_at=None)
    DonorProfile.objects.filter(pk=donor.pk).update(**updates)
    for field, value in updates.items():
        setattr(donor, field, value)
    return True


def apply_uploads(donor, *, photo=None, id_proof=None, remove_photo=False, remove_id=False):
    """
    Apply whatever the form carried. Returns (done, failed): lists of
    'photo' / 'photo_removed' / 'id' / 'id_removed' for each action that succeeded / failed.
    A new file always wins over a "remove" tick for the same slot.
    """
    done, failed = [], []

    def run(ok, label):
        (done if ok else failed).append(label)

    if photo is not None:
        run(store_file(donor, 'photo', photo), 'photo')
    elif remove_photo and donor.has_profile_photo:
        run(remove_file(donor, 'photo'), 'photo_removed')

    if id_proof is not None:
        run(store_file(donor, 'id', id_proof), 'id')
    elif remove_id and donor.has_id_proof:
        run(remove_file(donor, 'id'), 'id_removed')
    return done, failed
