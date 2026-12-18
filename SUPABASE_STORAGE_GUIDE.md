# SANJEEVANI – Private uploads (profile photo + ID proof) on Supabase Storage

Files are stored in a **private** Supabase Storage bucket. PostgreSQL keeps only the *path* of each file
(`DonorProfile.profile_photo_path`, `id_proof_path`). Only the Django server talks to Supabase.

## 1. How access works

| Who | What they can do |
|---|---|
| Visitor / anyone not logged in | Nothing. Every file URL redirects to login. Search results contain no photo, no document, no path. |
| Donor | Upload / replace / remove **their own** photo and ID. Opens only their own files (`/profile/photo/`, `/profile/id-proof/` are looked up from the logged-in user – there is no id in the URL to tamper with). |
| Other donors / receivers | Cannot open anyone else's files. |
| Staff **with** the Django permission `core.view_donorprofile` (superusers always have it) | Open a donor's photo / ID from the staff dashboard or Django admin. **Every ID access is written to the Activity Log.** |
| Staff without that permission | 403. |

An authorised request gets a **302 redirect to a Supabase signed URL that expires after 60 seconds**
(`SIGNED_URL_TTL_SECONDS`). The response is `Cache-Control: no-store`, `Referrer-Policy: no-referrer`,
`X-Robots-Tag: noindex`. The bucket's own URL is never put in any page.

Server-side validation (the browser checks are convenience only): extension whitelist, declared MIME type,
size limit (5 MB each), **real content check** (magic bytes) and a full image decode with Pillow
(corrupt files and decompression bombs are rejected). Profile photos are additionally re-encoded: EXIF/GPS
metadata is stripped and the image is downscaled to max 1024 px. ID images/PDFs are stored byte-for-byte.
Stored file names are random (`id-proofs/donor-<id>/<32 hex>.pdf`); the visitor's file name is never used,
so path traversal and collisions are impossible.

Replacing a file: **upload new → save path in DB → delete old** (if the DB step fails the new file is removed).
Removing a file: **delete from storage → clear the DB path** (if deletion fails the path is kept so the donor
can retry). If deleting the *old* file after a replacement fails, a warning
`Orphaned upload could not be deleted: <path>` appears in the logs; delete that object in the Supabase dashboard.

## 2. Create the private bucket (pick one)

**A. Dashboard:** Supabase → *Storage* → *New bucket* → name `sanjeevani-uploads` → **leave "Public bucket" OFF** →
(optional) file size limit 5 MB, allowed MIME types `image/jpeg, image/png, image/webp, application/pdf` → Create.
No sub-folders need creating; `profile-photos/` and `id-proofs/` appear when the first file is uploaded.

**B. Command (after setting the env vars below):**
```powershell
python manage.py setup_supabase_storage
```
Creates the bucket as private with the same size/MIME limits; safe to run repeatedly.

### Access policies (important)
Supabase enforces Row Level Security on `storage.objects`. With **no policy** granting access to this bucket,
`anon` and `authenticated` users are denied everything – this is what we want. The Django server uses the
`service_role` key, which bypasses RLS, so uploads still work. So: **do not add any policy for this bucket.**
To audit, run in the Supabase SQL editor:
```sql
select policyname, roles, cmd, qual from pg_policies
where schemaname = 'storage' and tablename = 'objects';
```
If any row mentions `sanjeevani-uploads` (or has no bucket condition at all) and applies to `anon`, `public`
or `authenticated`, drop it: `drop policy "<policyname>" on storage.objects;`

## 3. Environment variables

| Variable | Required | Notes |
|---|---|---|
| `SUPABASE_URL` | yes | e.g. `https://<project-ref>.supabase.co` (Project Settings → API) |
| `SUPABASE_SERVICE_ROLE_KEY` | yes | **Secret.** Project Settings → API → `service_role`. Set it only in Render/`.env`. Never in templates, JavaScript or GitHub. If it ever leaks, rotate it in Supabase. |
| `SUPABASE_STORAGE_BUCKET` | no | default `sanjeevani-uploads` |
| `UPLOADS_BACKEND` | no | `supabase` (default). `local` = development only, needs `DEBUG=True`, stores in `./private_uploads` (git-ignored) |
| `PROFILE_PHOTO_MAX_MB`, `ID_PROOF_MAX_MB` | no | default 5 each (the hint text under the fields says "5 MB") |
| `SIGNED_URL_TTL_SECONDS` | no | default 60 |

On Render: add `SUPABASE_URL` and `SUPABASE_SERVICE_ROLE_KEY` under *Environment* (they are declared in
`render.yaml` as `sync: false`, so Render asks for them). If they are missing, the site keeps working:
uploads show "File uploads are temporarily unavailable" and everything else is unaffected.

## 4. Deploy / update steps (Windows PowerShell for local, Render for production)

```powershell
cd sanjeevaniweb
.\venv\Scripts\Activate.ps1            # your existing virtual environment
pip install -r requirements.txt        # adds `requests`
python manage.py migrate               # applies 0004_donor_uploads (adds 4 columns, no data touched)
python manage.py recalculate_availability   # one-off: brings existing donors in line with the automatic rules
python manage.py setup_supabase_storage     # only if you chose option B above
python manage.py test core             # 123 tests
python manage.py runserver
```
`build.sh` (Render) now also runs `recalculate_availability` after `migrate`.

**Local development without Supabase:** put `DEBUG=True` and `UPLOADS_BACKEND=local` in `.env`.

## 5. Manual test script

1. Register a new donor, tick the health declaration, choose "First-time donor" → dashboard shows **Available**; no switch to press.
2. Register/Update a donor with a donation date of today → **Temporarily unavailable**, next eligible date = +3 calendar months shown in the banner.
3. In the admin set a donation's date to 4 months ago (or run `python manage.py recalculate_availability`) → **Available** again, with no manual step.
4. Edit Profile → choose a photo: the preview appears before saving; Save → photo shows on the dashboard. Choose another → old object disappears from the bucket (check *Storage* in Supabase).
5. Upload a PDF ID → "Uploaded · View" opens it (the address bar shows a `…supabase.co/storage/v1/object/sign/…?token=` link that stops working after ~1 minute).
6. Log out, open `/profile/id-proof/` → redirected to login. Copy an expired signed link → Supabase refuses it.
7. Try uploading `notes.txt`, a renamed `.exe`, or a 10 MB image → rejected with a message; nothing is saved.
8. `/donors/` → available **and** unavailable donors listed, filters work, no photo/ID anywhere in the HTML (view source).
9. Admin → Staff dashboard / Django admin donor page → photo/ID links visible only to users with the donor *view* permission; opening an ID creates an `admin_view_id_proof` Activity Log entry.

## 6. What was and was not verified

Verified by running code: 123 automated tests (including upload validation, replacement/removal without
orphans, failure handling, private-access rules, public-page leak checks), the migration on a database that
already held donors, and a live HTTP smoke test (register with files, view, replace, access as anonymous,
Malayalam page) using the `local` backend.

**Not verified: talking to the real Supabase Storage API.** The sandbox cannot reach Supabase, so
`core/storage.py` was tested against mocked HTTP responses that follow Supabase's documented REST endpoints
(`/storage/v1/object/...`, `/object/sign/...`, `/bucket`). Please run steps 4–6 of the manual test once on
your real project. Also not done: PostgreSQL itself (tests use SQLite) – the migration is four plain
`ADD COLUMN`s, which PostgreSQL handles safely.

## 7. Limitations / notes
* PDFs are checked by signature and size only – they are not scanned for malware or embedded scripts. Staff should open ID PDFs in a normal, up-to-date viewer.
* Photos are not shown in public search (privacy). They appear on the donor's own dashboard and to permitted staff. Showing them to logged-in receivers would be a small change but a deliberate privacy decision.
* "Remove" and "replace" are the donor's tools to delete an ID; deleting a donor account is not part of this change.
* Malayalam text for the new strings is machine-written – please have a Malayalam speaker proof-read `core/translations.py` (last ~42 entries).
