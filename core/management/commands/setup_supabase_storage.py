from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from core.storage import StorageError, SupabaseStorage
from core.uploads import ID_TYPES


class Command(BaseCommand):
    help = ('Create the PRIVATE Supabase Storage bucket (default: sanjeevani-uploads) if it does not '
            'exist. Safe to run repeatedly. Needs SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY.')

    def handle(self, *args, **opts):
        if not (settings.SUPABASE_URL and settings.SUPABASE_SERVICE_ROLE_KEY):
            raise CommandError('Set SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY in the environment first.')
        storage = SupabaseStorage(settings.SUPABASE_URL, settings.SUPABASE_SERVICE_ROLE_KEY,
                                  settings.SUPABASE_STORAGE_BUCKET, settings.SUPABASE_REQUEST_TIMEOUT)
        mimes = sorted({mime for _ext, mime in ID_TYPES.values()})
        limit = max(settings.PROFILE_PHOTO_MAX_BYTES, settings.ID_PROOF_MAX_BYTES)
        try:
            outcome = storage.ensure_bucket(limit, mimes)
        except StorageError as exc:
            raise CommandError(str(exc))
        self.stdout.write(self.style.SUCCESS(
            f'Bucket "{settings.SUPABASE_STORAGE_BUCKET}" {outcome} (private).'))
        self.stdout.write('Reminder: do not add any public/anon storage policies for this bucket.')
