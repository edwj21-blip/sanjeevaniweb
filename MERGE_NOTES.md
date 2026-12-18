# Merge notes
Base code = sanjeevaniweb-copy (newer; superset of sanjeevani_orginal).
Config = sanjeevani_orginal .env (live Supabase project iuibozszqkxgiyypsypt, eu-west-1 pooler).

New vs original: migration 0005 (DonorProfile verification fields, DeviceToken, VerificationAttempt),
OCR ID check (core/ocr.py), device recognition, separate /admin-login/, staff activity log,
registration success page, logos/favicons, 32 tests, 3 new requirements (rapidocr, pypdfium2, pypdf).

Run (PowerShell, inside this folder, venv active):
  pip install -r requirements.txt
  python manage.py migrate        # applies 0005 to Supabase (additive, existing rows -> NOT_CHECKED)
  python manage.py recalculate_availability
  python manage.py runserver
