"""
Comprehensive test suite for Sanjeevani Blood Donation Network (Copy).
Runs strictly against isolated test DB + local test storage, with push/email disabled.
"""
import io
import json
from datetime import date, timedelta
from unittest import mock

from django.conf import settings
from django.contrib.auth.models import Permission, User
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client, TestCase, override_settings
from PIL import Image, ImageDraw, ImageFont

from . import eligibility
from .device_auth import hash_device_token
from .models import (
    ActivityLog, CallRecord, DeviceToken, DonationRecord,
    DonorContactRequest, DonorProfile, VerificationAttempt,
)
from .ocr import extract_dates, name_matches_lines, normalize_name_tokens, verify_id_document
from .storage import LocalPrivateStorage, StorageError, SupabaseStorage, get_storage, is_safe_path
from .uploads import sniff_kind, validate_id_proof, validate_profile_photo

PW = 'TestPass#12345'


def png_bytes(size=(80, 80), color=(200, 40, 40)):
    buf = io.BytesIO()
    Image.new('RGB', size, color).save(buf, 'PNG')
    return buf.getvalue()


def jpeg_bytes(size=(80, 80)):
    buf = io.BytesIO()
    Image.new('RGB', size, (30, 120, 60)).save(buf, 'JPEG')
    return buf.getvalue()


def webp_bytes(size=(80, 80)):
    buf = io.BytesIO()
    Image.new('RGB', size, (20, 80, 160)).save(buf, 'WEBP')
    return buf.getvalue()


def synthetic_id_card_png(lines):
    """Create an in-memory PNG containing readable synthetic ID card text (not real PII)."""
    img = Image.new('RGB', (900, 360), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype('arial.ttf', 28)
    except OSError:
        font = ImageFont.load_default()
    y = 40
    for line in lines:
        draw.text((40, y), line, fill=(10, 10, 10), font=font)
        y += 65
    buf = io.BytesIO()
    img.save(buf, 'PNG')
    return buf.getvalue()


def minimal_pdf_bytes():
    """Minimal syntactically valid 1-page blank PDF."""
    return (
        b'%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n'
        b'2 0 obj<</Type/Pages/Count 1/Kids[3 0 R]>>endobj\n'
        b'3 0 obj<</Type/Page/MediaBox[0 0 200 200]/Parent 2 0 R>>endobj\n'
        b'xref\n0 4\n0000000000 65535 f \n0000000009 00000 n \n'
        b'0000000052 00000 n \n0000000101 00000 n \n'
        b'trailer<</Size 4/Root 1 0 R>>\nstartxref\n169\n%%EOF\n'
    )


def up(name, data, ctype):
    return SimpleUploadedFile(name, data, content_type=ctype)


def make_legacy_donor(mobile='9876500001', full_name='Legacy Donor', dob=date(1994, 5, 10),
                      blood_group='O+', district='ernakulam', is_available=True,
                      verification_status='NOT_CHECKED'):
    parts = full_name.split(' ', 1)
    user = User.objects.create_user(
        username=mobile, password=PW,
        first_name=parts[0], last_name=parts[1] if len(parts) > 1 else '',
    )
    return DonorProfile.objects.create(
        user=user, mobile=mobile, blood_group=blood_group, district=district,
        locality='Kakkanad', date_of_birth=dob, is_available=is_available,
        health_declaration=True, show_in_directory=True, share_contact=True,
        verification_status=verification_status,
    )


@override_settings(VAPID_PUBLIC_KEY='', VAPID_PRIVATE_KEY='', RUN_JOBS_IN_REQUEST=False)
class CopyIsolatedTestBase(TestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self._tmp_dir = __import__('tempfile').TemporaryDirectory()
        self._override = override_settings(
            DEBUG=True,
            UPLOADS_BACKEND='local',
            LOCAL_PRIVATE_UPLOAD_ROOT=self._tmp_dir.name,
        )
        self._override.enable()

    def tearDown(self):
        self._override.disable()
        self._tmp_dir.cleanup()
        super().tearDown()


class HealthAndStorageTests(CopyIsolatedTestBase):
    def test_health_endpoint_ok(self):
        r = self.client.get('/health/')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()['database'], 'ok')

    def test_local_private_storage_roundtrip_and_traversal_block(self):
        st = get_storage()
        self.assertIsInstance(st, LocalPrivateStorage)
        p = 'id-proofs/donor-5/' + 'a' * 32 + '.pdf'
        st.upload(p, minimal_pdf_bytes(), 'application/pdf')
        self.assertEqual(st.read(p), minimal_pdf_bytes())
        with self.assertRaises(StorageError):
            st.read('../../etc/passwd')
        st.delete(p)
        with self.assertRaises(StorageError):
            st.read(p)

    @override_settings(UPLOADS_BACKEND='supabase', SUPABASE_URL='https://example.supabase.co',
                       SUPABASE_SERVICE_ROLE_KEY='TEST_ONLY_SECRET', SUPABASE_STORAGE_BUCKET='test-bucket')
    def test_supabase_bucket_private_and_signed_url_never_leaks_key(self):
        st = get_storage()
        self.assertIsInstance(st, SupabaseStorage)
        missing = mock.Mock(status_code=404)
        created = mock.Mock(status_code=200)
        with mock.patch('requests.request', side_effect=[missing, created]) as req:
            self.assertEqual(st.ensure_bucket(5 * 1024 * 1024, ['application/pdf']), 'created')
            self.assertIs(req.call_args.kwargs['json']['public'], False)

        path = 'id-proofs/donor-9/' + 'b' * 32 + '.pdf'
        sign_resp = mock.Mock(status_code=200)
        sign_resp.json.return_value = {'signedURL': f'/object/sign/test-bucket/{path}?token=abc'}
        with mock.patch('requests.request', return_value=sign_resp):
            url = st.signed_url(path)
            self.assertTrue(url.startswith('https://example.supabase.co/storage/v1/object/sign/test-bucket/'))
            self.assertNotIn('TEST_ONLY_SECRET', url)

    def test_setup_supabase_storage_requires_credentials(self):
        with override_settings(SUPABASE_URL='', SUPABASE_SERVICE_ROLE_KEY=''):
            with self.assertRaises(CommandError):
                call_command('setup_supabase_storage')


class UploadValidationAndPrivacyTests(CopyIsolatedTestBase):
    def test_file_type_size_and_content_validation(self):
        from django.core.exceptions import ValidationError
        self.assertEqual(sniff_kind(jpeg_bytes()[:16]), 'jpg')
        self.assertEqual(sniff_kind(png_bytes()[:16]), 'png')
        self.assertEqual(sniff_kind(webp_bytes()[:16]), 'webp')
        self.assertEqual(sniff_kind(minimal_pdf_bytes()[:16]), 'pdf')

        clean_photo = validate_profile_photo(up('me.png', png_bytes(), 'image/png'))
        self.assertEqual(clean_photo.ext, 'png')
        clean_id = validate_id_proof(up('id.pdf', minimal_pdf_bytes(), 'application/pdf'))
        self.assertEqual(clean_id.ext, 'pdf')

        # WebP rejected for ID proof; executable / spoofed files rejected
        with self.assertRaises(ValidationError):
            validate_id_proof(up('id.webp', webp_bytes(), 'image/webp'))
        with self.assertRaises(ValidationError):
            validate_id_proof(up('id.exe', b'MZ' + b'0' * 40, 'application/octet-stream'))
        with self.assertRaises(ValidationError):
            validate_id_proof(up('fake.pdf', b'not a pdf', 'application/pdf'))
        with self.assertRaises(ValidationError):
            validate_profile_photo(up('fake.png', b'not an image', 'image/png'))

    def test_private_endpoints_block_unauthorized_and_allow_authorized_with_audit(self):
        d1 = make_legacy_donor('9876500010', 'Donor One')
        d2 = make_legacy_donor('9876500011', 'Donor Two')
        st = get_storage()
        p_photo = f'profile-photos/donor-{d1.pk}/' + 'a' * 32 + '.png'
        p_id = f'id-proofs/donor-{d1.pk}/' + 'b' * 32 + '.png'
        st.upload(p_photo, png_bytes(), 'image/png')
        st.upload(p_id, png_bytes(), 'image/png')
        DonorProfile.objects.filter(pk=d1.pk).update(profile_photo_path=p_photo, id_proof_path=p_id)

        anon = Client()
        for url in ('/profile/photo/', '/profile/id-proof/'):
            resp = anon.get(url)
            self.assertEqual(resp.status_code, 302)
            self.assertIn('/login/', resp['Location'])
        for url in (f'/staff/donors/{d1.pk}/id-proof/', f'/staff/donors/{d1.pk}/photo/'):
            resp = anon.get(url)
            self.assertEqual(resp.status_code, 302)
            self.assertIn('/admin-login/', resp['Location'])

        # Another donor cannot access d1's document
        c2 = Client()
        c2.login(username=d2.mobile, password=PW)
        self.assertEqual(c2.get('/profile/id-proof/').status_code, 404)
        r_staff_denied = c2.get(f'/staff/donors/{d1.pk}/id-proof/')
        self.assertEqual(r_staff_denied.status_code, 302)
        self.assertIn('/admin-login/', r_staff_denied['Location'])

        # Owner can access own private files
        c1 = Client()
        c1.login(username=d1.mobile, password=PW)
        ok_id = c1.get('/profile/id-proof/')
        self.assertEqual(ok_id.status_code, 200)
        self.assertIn('no-store', ok_id['Cache-Control'])

        # Staff without permission -> 403; permitted staff -> 200 + audit log
        staff = User.objects.create_user('staff_no_perm', password=PW, is_staff=True)
        cs = Client()
        cs.login(username='staff_no_perm', password=PW)
        self.assertEqual(cs.get(f'/staff/donors/{d1.pk}/id-proof/').status_code, 403)

        staff.user_permissions.add(Permission.objects.get(codename='view_donorprofile'))
        cs = Client()
        cs.login(username='staff_no_perm', password=PW)
        self.assertEqual(cs.get(f'/staff/donors/{d1.pk}/id-proof/').status_code, 200)
        self.assertTrue(ActivityLog.objects.filter(user=staff, action='admin_view_id_proof').exists())

        # Nothing private leaks in public HTML
        body = anon.get('/donors/').content.decode('utf-8')
        self.assertNotIn(p_id, body)
        self.assertNotIn(p_photo, body)
        self.assertNotIn('/profile/id-proof/', body)


class OCRNameAndDOBMatchingTests(CopyIsolatedTestBase):
    def test_real_local_ocr_extracts_synthetic_id_card(self):
        card_png = synthetic_id_card_png([
            'GOVERNMENT SAMPLE ID',
            'Name: Arjun B Nair',
            'DOB: 15/08/1995',
            'ID: XXXX-XXXX-1234',
        ])
        clean = validate_id_proof(up('sample_id.png', card_png, 'image/png'))
        res = verify_id_document(clean, 'Arjun B Nair', date(1995, 8, 15))
        self.assertTrue(res.matched, res.message)
        self.assertEqual(res.status, 'MATCHED')

    def test_name_normalization_initials_spacing_capitals_and_malayalam_unicode(self):
        self.assertEqual(normalize_name_tokens('  A. B.  NAIR '), ['a', 'b', 'nair'])
        self.assertTrue(name_matches_lines('A. B. Nair', ['Name: Arjun B Nair']))
        self.assertTrue(name_matches_lines('ARJUN   B   NAIR', ['arjun b. nair']))
        self.assertTrue(name_matches_lines('സഞ്ജീവനി   നായർ', ['പേര്: സഞ്ജീവനി നായർ']))
        self.assertFalse(name_matches_lines('Rahul Menon', ['Name: Arjun B Nair']))

    def test_date_extraction_formats(self):
        dates = extract_dates('DOB: 15/08/1995 Alt 1990-02-01 Issued 05 Aug 1998')
        self.assertIn(date(1995, 8, 15), dates)
        self.assertIn(date(1990, 2, 1), dates)
        self.assertIn(date(1998, 8, 5), dates)

    def test_ocr_mismatch_underage_unreadable_and_unavailable(self):
        clean = validate_id_proof(up('id.png', png_bytes(), 'image/png'))
        adult_dob = date(1995, 8, 15)

        with mock.patch('core.ocr.extract_lines_from_upload', return_value=['Name: Rahul Menon', 'DOB: 15/08/1995']):
            res = verify_id_document(clean, 'Arjun B Nair', adult_dob)
            self.assertEqual((res.status, res.reason_code), ('REJECTED', 'name_mismatch'))

        with mock.patch('core.ocr.extract_lines_from_upload', return_value=['Name: Arjun B Nair', 'DOB: 16/08/1995']):
            res = verify_id_document(clean, 'Arjun B Nair', adult_dob)
            self.assertEqual((res.status, res.reason_code), ('REJECTED', 'dob_mismatch'))

        with mock.patch('core.ocr.extract_lines_from_upload', return_value=[]):
            res = verify_id_document(clean, 'Arjun B Nair', adult_dob)
            self.assertEqual((res.status, res.reason_code), ('REJECTED', 'unreadable'))

        underage_dob = date.today() - timedelta(days=17 * 365)
        res = verify_id_document(clean, 'Arjun B Nair', underage_dob)
        self.assertEqual((res.status, res.reason_code), ('REJECTED', 'underage'))

        with override_settings(OCR_ENABLED=False):
            res = verify_id_document(clean, 'Arjun B Nair', adult_dob)
            self.assertEqual((res.status, res.reason_code), ('OCR_UNAVAILABLE', 'ocr_unavailable'))

    def test_aadhaar_layout_to_name_beside_photo_and_malayalam_matching(self):
        from .ocr import extract_contextual_name_candidates
        clean = validate_id_proof(up('aadhaar_sample.png', png_bytes(), 'image/png'))
        ocr_lines = [
            'Government of India',
            'To',
            'Ehwia bsuph',
            'PIN Code: 689573',
            'Elwia Josph',
            'BlwiJoseph',
            'DOB: 21/01/2005',
            'Name: Edwin Joseph',
        ]
        cands = extract_contextual_name_candidates(ocr_lines)
        self.assertIn('Ehwia bsuph', cands)
        self.assertIn('Elwia Josph', cands)
        self.assertIn('BlwiJoseph', cands)

        # Simulates low-res compressed Aadhaar where only noisy OCR variants appear
        noisy_only = [
            'Government of India',
            'To',
            'Ehwia bsuph',
            'Unique Identification Authority of India',
            'Elwia Josph',
            'BlwiJoseph',
            'D0: 21/01/2005',
        ]
        dob_ok = date(2005, 1, 21)
        with mock.patch('core.ocr.extract_lines_from_upload', return_value=noisy_only):
            self.assertEqual(verify_id_document(clean, 'Edwin Joseph', dob_ok).status, 'MATCHED')
            self.assertEqual(verify_id_document(clean, 'E. Joseph', dob_ok).status, 'MATCHED')
            self.assertEqual(verify_id_document(clean, 'എഡ്വിൻ ജോസഫ്', dob_ok).status, 'MATCHED')
            # Different first name or different DOB must still be rejected
            self.assertEqual(verify_id_document(clean, 'Kevin Joseph', dob_ok).status, 'REJECTED')
            self.assertEqual(verify_id_document(clean, 'Rahul Menon', dob_ok).status, 'REJECTED')
            self.assertEqual(verify_id_document(clean, 'Edwin Joseph', date(2005, 1, 22)).reason_code, 'dob_mismatch')

    def test_multipass_ocr_reads_small_card_and_rejects_blank_image(self):
        # Blank PNG must never be approved
        blank_clean = validate_id_proof(up('blank.png', png_bytes((300, 150), (255, 255, 255)), 'image/png'))
        blank_res = verify_id_document(blank_clean, 'Edwin Joseph', date(2005, 1, 21))
        self.assertEqual(blank_res.status, 'REJECTED')
        self.assertIn(blank_res.reason_code, ('unreadable', 'dob_unreadable'))

        # Synthetic e-Aadhaar style PNG with "To" block + card front beside DOB -> multi-pass real OCR
        tall_img = Image.new('RGB', (720, 1100), (255, 255, 255))
        draw = ImageDraw.Draw(tall_img)
        try:
            font = ImageFont.truetype('arial.ttf', 20)
        except OSError:
            font = ImageFont.load_default()
        draw.text((60, 210), 'To', fill=(15, 15, 15), font=font)
        draw.text((60, 240), 'Edwin Joseph', fill=(15, 15, 15), font=font)
        draw.text((220, 710), 'Edwin Joseph', fill=(15, 15, 15), font=font)
        draw.text((220, 742), 'DOB: 21/01/2005', fill=(15, 15, 15), font=font)
        buf = io.BytesIO()
        tall_img.save(buf, 'JPEG', quality=75)
        card_clean = validate_id_proof(up('tall_id.jpg', buf.getvalue(), 'image/jpeg'))
        res = verify_id_document(card_clean, 'എഡ്വിൻ ജോസഫ്', date(2005, 1, 21))
        self.assertEqual(res.status, 'MATCHED', res.message)


class RegistrationWorkflowAndDeviceTokenTests(CopyIsolatedTestBase):
    def payload(self, **overrides):
        data = {
            'full_name': 'Arjun B Nair',
            'mobile': '9876543210',
            'password': PW,
            'confirm_password': PW,
            'date_of_birth': '1995-08-15',
            'blood_group': 'O+',
            'district': 'ernakulam',
            'locality': 'Kakkanad',
            'donation_history_choice': 'first_time',
            'last_donation_type': 'whole_blood',
            'ocr_consent': 'on',
            'share_contact': 'on',
            'health_declaration': 'on',
            'show_in_directory': 'on',
            'profile_photo': up('photo.jpg', jpeg_bytes(), 'image/jpeg'),
            'id_proof': up('id.png', png_bytes(), 'image/png'),
        }
        data.update(overrides)
        return data

    def test_successful_registration_sets_matched_status_device_cookie_and_no_certificate(self):
        with mock.patch('core.ocr.extract_lines_from_upload', return_value=['Name: Arjun B Nair', 'DOB: 15/08/1995']):
            r = self.client.post('/register/', self.payload())
        self.assertRedirects(r, '/register/success/')
        donor = DonorProfile.objects.get(mobile='9876543210')
        self.assertEqual(donor.verification_status, 'MATCHED')
        self.assertEqual(donor.verification_result, 'Details matched')
        self.assertTrue(donor.registration_code.startswith('SJ-'))
        self.assertIsNotNone(donor.verification_checked_at)
        self.assertIsNotNone(donor.verification_consent_at)
        self.assertTrue(donor.is_available)
        self.assertTrue(donor.has_profile_photo)
        self.assertTrue(donor.has_id_proof)
        self.assertEqual(VerificationAttempt.objects.filter(outcome='MATCHED', donor=donor).count(), 1)

        # Cookie set as HttpOnly, contains raw token while DB stores ONLY SHA-256 hash
        cookie_name = settings.DEVICE_TOKEN_COOKIE_NAME
        self.assertIn(cookie_name, r.cookies)
        raw_token = r.cookies[cookie_name].value
        self.assertTrue(r.cookies[cookie_name]['httponly'])
        tok = DeviceToken.objects.get(donor=donor)
        self.assertEqual(tok.token_hash, hash_device_token(raw_token))
        self.assertNotEqual(tok.token_hash, raw_token)

        # Success page shows Registration ID and Details matched, NO certificate download
        page = self.client.get('/register/success/')
        self.assertContains(page, donor.registration_code)
        self.assertContains(page, 'Details matched')
        self.assertNotContains(page, 'Download Certificate')

        # Returning browser recognizes device even after session logout; revoke clears it; login recovers it
        self.client.get('/logout/')
        reg_get = self.client.get('/register/')
        self.assertContains(reg_get, 'already recognized')
        rev = self.client.post('/device/revoke/')
        self.assertEqual(rev.status_code, 302)
        tok.refresh_from_db()
        self.assertTrue(tok.is_revoked)

        # Login with mobile + password issues a fresh DeviceToken cookie (recovery method)
        login_resp = self.client.post('/login/', {'mobile': '9876543210', 'password': PW})
        self.assertEqual(login_resp.status_code, 302)
        self.assertIn(cookie_name, login_resp.cookies)
        self.assertEqual(DeviceToken.objects.filter(donor=donor, is_revoked=False).count(), 1)

    def test_missing_photo_id_or_consent_and_duplicate_blocked(self):
        for field in ('profile_photo', 'id_proof', 'ocr_consent'):
            data = self.payload()
            data.pop(field)
            r = self.client.post('/register/', data)
            self.assertEqual(r.status_code, 200, field)
            self.assertFalse(DonorProfile.objects.exists(), field)

        make_legacy_donor('9876543210')
        with mock.patch('core.ocr.extract_lines_from_upload', return_value=['Name: Arjun B Nair', 'DOB: 15/08/1995']):
            r = self.client.post('/register/', self.payload())
        self.assertEqual(r.status_code, 200)
        self.assertEqual(DonorProfile.objects.count(), 1)

    def test_mismatch_upload_failure_and_ocr_failure_leave_zero_partial_donors_and_allow_reupload(self):
        # 1. DOB mismatch -> blocked, attempt logged, no User/DonorProfile
        with mock.patch('core.ocr.extract_lines_from_upload', return_value=['Name: Arjun B Nair', 'DOB: 01/01/1990']):
            r = self.client.post('/register/', self.payload())
        self.assertEqual(r.status_code, 200)
        self.assertFalse(User.objects.exists())
        self.assertEqual(VerificationAttempt.objects.filter(outcome='REJECTED', reason_code='dob_mismatch').count(), 1)

        # 2. OCR failure -> blocked, not approved
        with override_settings(OCR_ENABLED=False):
            r = self.client.post('/register/', self.payload())
        self.assertEqual(r.status_code, 200)
        self.assertFalse(DonorProfile.objects.exists())
        self.assertEqual(VerificationAttempt.objects.filter(outcome='OCR_UNAVAILABLE').count(), 1)

        # 3. Upload storage failure -> atomic rollback (no half-created user/donor or orphan file!)
        with mock.patch('core.ocr.extract_lines_from_upload', return_value=['Name: Arjun B Nair', 'DOB: 15/08/1995']), \
             mock.patch('core.views.store_file', return_value=False):
            r = self.client.post('/register/', self.payload())
        self.assertEqual(r.status_code, 200)
        self.assertFalse(User.objects.exists())
        self.assertFalse(DonorProfile.objects.exists())
        self.assertEqual(VerificationAttempt.objects.filter(outcome='UPLOAD_FAILED').count(), 1)

        # 4. Re-upload with matching document now succeeds cleanly
        with mock.patch('core.ocr.extract_lines_from_upload', return_value=['Name: Arjun B Nair', 'DOB: 15/08/1995']):
            r = self.client.post('/register/', self.payload())
        self.assertRedirects(r, '/register/success/')
        self.assertEqual(DonorProfile.objects.count(), 1)


class DirectoryEligibilityWorkflowAndAdminTests(CopyIsolatedTestBase):
    def test_directory_enforces_matched_or_legacy_not_checked_on_server(self):
        legacy = make_legacy_donor('9876500101', 'Legacy Visible', verification_status='NOT_CHECKED')
        matched = make_legacy_donor('9876500102', 'Matched Visible', verification_status='MATCHED')
        rejected = make_legacy_donor('9876500103', 'Rejected Hidden', verification_status='REJECTED')
        unavail_ocr = make_legacy_donor('9876500104', 'OCR Hidden', verification_status='OCR_UNAVAILABLE')

        page = self.client.get('/donors/')
        self.assertContains(page, 'Legacy Visible')
        self.assertContains(page, 'Matched Visible')
        self.assertNotContains(page, 'Rejected Hidden')
        self.assertNotContains(page, 'OCR Hidden')

        # Server-side enforcement on direct donor detail and call API
        self.assertEqual(self.client.get(f'/donors/{rejected.pk}/').status_code, 404)
        self.assertEqual(self.client.get(f'/donors/{matched.pk}/').status_code, 302)

        receiver = User.objects.create_user('9000000002', password=PW)
        c = Client()
        c.login(username='9000000002', password=PW)
        self.assertEqual(c.post(f'/api/call-start/{rejected.pk}/').status_code, 404)
        self.assertEqual(c.post(f'/api/call-start/{unavail_ocr.pk}/').status_code, 404)
        self.assertEqual(c.post(f'/api/call-start/{matched.pk}/').status_code, 200)

        # Prevent circular lint unused warnings while verifying both records exist
        self.assertEqual(legacy.verification_status, 'NOT_CHECKED')

    def test_three_month_eligibility_preserved_independently_of_details_matched(self):
        last_month = date.today() - timedelta(days=25)
        with mock.patch('core.ocr.extract_lines_from_upload', return_value=['Name: Meera Nair', 'DOB: 10/04/1996']):
            r = self.client.post('/register/', {
                'full_name': 'Meera Nair', 'mobile': '9876511122', 'password': PW, 'confirm_password': PW,
                'date_of_birth': '1996-04-10', 'blood_group': 'A+', 'district': 'kottayam',
                'locality': 'Pala', 'donation_history_choice': 'previously_donated',
                'last_donation_date': last_month.isoformat(), 'last_donation_type': 'whole_blood',
                'ocr_consent': 'on', 'share_contact': 'on', 'health_declaration': 'on', 'show_in_directory': 'on',
                'profile_photo': up('p.png', png_bytes(), 'image/png'),
                'id_proof': up('id.png', png_bytes(), 'image/png'),
            })
        self.assertRedirects(r, '/register/success/')
        d = DonorProfile.objects.get(mobile='9876511122')
        self.assertEqual(d.verification_status, 'MATCHED')
        self.assertFalse(d.is_available)
        self.assertEqual(d.next_eligible_date, eligibility.add_calendar_months(last_month, 3))

    def test_admin_dashboard_metrics_bilingual_and_existing_call_hospital_flows(self):
        donor = make_legacy_donor('9876522233', 'Suresh Kumar', verification_status='MATCHED')
        VerificationAttempt.objects.create(outcome='REJECTED', reason_code='dob_mismatch', reason_message='Mismatch')

        # Bilingual switching + mobile responsive meta viewport
        self.client.post('/set-language/', {'language': 'ml', 'next': '/'})
        home_ml = self.client.get('/')
        self.assertContains(home_ml, 'ജീവൻ രക്ഷിക്കാം, പ്രതീക്ഷ പകരാം.')
        self.assertContains(home_ml, 'name="viewport"')

        # Receiver call outcome -> confirmation request -> accept -> hospital -> WhatsApp preview
        receiver = User.objects.create_user('9000000099', password=PW, first_name='Ramesh')
        rc = Client()
        rc.login(username='9000000099', password=PW)
        start = rc.post(f'/api/call-start/{donor.pk}/').json()
        call_id = start['call_id']

        no_ans = rc.post(f'/api/call-outcome/{call_id}/', {'outcome': 'no_answer'}).json()
        self.assertFalse(no_ans['confirmation_created'])

        start2 = rc.post(f'/api/call-start/{donor.pk}/').json()
        agreed = rc.post(f'/api/call-outcome/{start2["call_id"]}/', {'outcome': 'verbally_agreed'}).json()
        self.assertTrue(agreed['confirmation_created'])
        req_id = agreed['request_id']

        dc = Client()
        dc.login(username=donor.mobile, password=PW)
        self.assertEqual(dc.post(f'/api/respond/{req_id}/', {'action': 'accept'}).json()['status'], 'donor_confirmed')

        save_h = rc.post(
            f'/hospital/{req_id}/save/',
            data=json.dumps({'name': 'General Hospital', 'address': 'MG Road', 'lat': '9.981600', 'lng': '76.299900', 'place_id': 'p1'}),
            content_type='application/json',
        )
        self.assertTrue(save_h.json()['ok'])
        share = rc.get(f'/hospital/{req_id}/share/')
        self.assertContains(share, 'General Hospital')
        self.assertContains(share, 'wa.me/919876522233')

        # Staff admin dashboard displays new registration/OCR metrics
        su = User.objects.create_superuser('adminuser', 'admin@example.com', PW)
        ac = Client()
        ac.login(username='adminuser', password=PW)
        dash = ac.get('/staff/dashboard/')
        self.assertEqual(dash.status_code, 200)
        self.assertContains(dash, 'Recent Document Matching Attempts')
        self.assertContains(dash, 'Mismatch')


class AdminLoginActivityLogAndLogoTests(CopyIsolatedTestBase):
    def test_admin_login_page_renders_with_emblem_and_no_otp_or_api_key(self):
        r = self.client.get('/admin-login/')
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'logo-emblem.png')
        self.assertContains(r, 'name="username"')
        self.assertContains(r, 'name="password"')
        self.assertNotContains(r, 'OTP')
        self.assertNotContains(r, 'API key')

    def test_admin_login_allows_staff_and_superuser_with_30_min_session_and_audit_log(self):
        staff = User.objects.create_user('staff_ok', password=PW, is_staff=True)
        c = Client()
        r = c.post('/admin-login/', {'username': 'staff_ok', 'password': PW})
        self.assertRedirects(r, '/staff/dashboard/')
        self.assertEqual(c.session.get_expiry_age(), settings.ADMIN_SESSION_AGE_SECONDS)
        self.assertTrue(ActivityLog.objects.filter(user=staff, action='admin_login').exists())

        su = User.objects.create_superuser('root_ok', 'root@example.com', PW)
        c2 = Client()
        r2 = c2.post('/admin-login/', {'username': 'root_ok', 'password': PW})
        self.assertRedirects(r2, '/staff/dashboard/')
        self.assertEqual(c2.session.get_expiry_age(), settings.ADMIN_SESSION_AGE_SECONDS)
        self.assertTrue(ActivityLog.objects.filter(user=su, action='admin_login').exists())

    def test_admin_login_rejects_donor_receiver_unknown_and_wrong_password_with_invalid_credentials(self):
        donor = make_legacy_donor('9876599901', 'Donor User')
        User.objects.create_user('9000099901', password=PW)
        User.objects.create_user('staff_real', password=PW, is_staff=True)

        for uname, pwd in [
            (donor.mobile, PW),
            ('9000099901', PW),
            ('nonexistent_user', PW),
            ('staff_real', 'WrongPassword!99'),
        ]:
            c = Client()
            cache.clear()
            r = c.post('/admin-login/', {'username': uname, 'password': pwd}, REMOTE_ADDR='10.0.0.9')
            self.assertEqual(r.status_code, 200)
            self.assertContains(r, 'Invalid credentials')
            self.assertNotIn('_auth_user_id', c.session)
            # Clear throttle between distinct cases
            from .models import LoginThrottle
            LoginThrottle.objects.all().delete()

    def test_admin_login_lockout_per_username_and_per_ip_after_5_failures_blocks_correct_password(self):
        User.objects.create_user('locked_admin', password=PW, is_staff=True)
        User.objects.create_user('other_admin', password=PW, is_staff=True)

        # 5 failed attempts on locked_admin from differing IPs lock locked_admin even from a new IP
        for i in range(5):
            r = Client().post(
                '/admin-login/',
                {'username': 'locked_admin', 'password': 'bad'},
                REMOTE_ADDR=f'10.1.0.{i + 10}',
            )
            self.assertEqual(r.status_code, 200)
        r_good_new_ip = Client().post(
            '/admin-login/',
            {'username': 'locked_admin', 'password': PW},
            REMOTE_ADDR='10.1.0.99',
        )
        self.assertEqual(r_good_new_ip.status_code, 200)
        self.assertContains(r_good_new_ip, '15 minutes')
        self.assertTrue(ActivityLog.objects.filter(action='admin_login_locked').exists())

        # Reset throttles and verify per-IP lockout after 5 failures from one IP blocks other usernames on that IP
        from .models import LoginThrottle
        LoginThrottle.objects.all().delete()
        for i in range(5):
            Client().post(
                '/admin-login/',
                {'username': f'probe_{i}', 'password': 'bad'},
                REMOTE_ADDR='10.2.0.55',
            )
        r_other = Client().post(
            '/admin-login/',
            {'username': 'other_admin', 'password': PW},
            REMOTE_ADDR='10.2.0.55',
        )
        self.assertEqual(r_other.status_code, 200)
        self.assertContains(r_other, '15 minutes')

    def test_admin_login_never_logs_typed_username_or_password_on_failure_or_lock(self):
        secret_pw = 'SuperSecretPass!987'
        secret_user = 'secret_typed_probe_user'
        for _ in range(6):
            self.client.post('/admin-login/', {'username': secret_user, 'password': secret_pw})
        logs = ActivityLog.objects.filter(action__in=('admin_login_failed', 'admin_login_locked'))
        self.assertTrue(logs.exists())
        for item in logs:
            self.assertNotIn(secret_user, item.description)
            self.assertNotIn(secret_pw, item.description)

    def test_admin_logout_requires_post_logs_event_and_redirects_to_admin_login(self):
        self.assertEqual(Client().get('/admin-logout/').status_code, 302)
        staff = User.objects.create_user('staff_out', password=PW, is_staff=True)
        c = Client()
        c.post('/admin-login/', {'username': 'staff_out', 'password': PW})
        self.assertEqual(c.get('/admin-logout/').status_code, 405)
        r = c.post('/admin-logout/')
        self.assertRedirects(r, '/admin-login/')
        self.assertNotIn('_auth_user_id', c.session)
        self.assertTrue(ActivityLog.objects.filter(user=staff, action='admin_logout').exists())

    def test_donor_login_refuses_staff_and_superuser_without_revealing_admin(self):
        User.objects.create_user('9876588801', password=PW, is_staff=True)
        User.objects.create_superuser('9876588802', 'su@example.com', PW)
        for uname in ('9876588801', '9876588802'):
            c = Client()
            r = c.post('/login/', {'mobile': uname, 'password': PW})
            self.assertEqual(r.status_code, 200)
            self.assertContains(r, 'Invalid mobile number or password.')
            self.assertNotIn('_auth_user_id', c.session)

    def test_staff_routes_redirect_anonymous_donors_and_receivers_to_admin_login(self):
        donor = make_legacy_donor('9876577701', 'Donor Block')
        User.objects.create_user('9000077701', password=PW)
        protected = [
            '/staff/dashboard/',
            '/staff/activity-log/',
            f'/staff/donors/{donor.pk}/photo/',
            f'/staff/donors/{donor.pk}/id-proof/',
        ]
        # Anonymous
        for url in protected:
            r = Client().get(url)
            self.assertEqual(r.status_code, 302, url)
            self.assertIn('/admin-login/', r['Location'])
        self.assertIn('/admin-login/', Client().post(f'/staff/donors/{donor.pk}/action/', {'action': 'hold'})['Location'])

        # Donor & Receiver
        for uname in (donor.mobile, '9000077701'):
            cl = Client()
            cl.login(username=uname, password=PW)
            for url in protected:
                r = cl.get(url)
                self.assertEqual(r.status_code, 302, f'{uname} {url}')
                self.assertIn('/admin-login/', r['Location'])

    def test_django_admin_login_redirects_to_custom_admin_login(self):
        r = self.client.get('/admin/login/?next=/admin/')
        self.assertEqual(r.status_code, 302)
        self.assertTrue(r['Location'].startswith('/admin-login/'))
        self.assertIn('next=/admin/', r['Location'])

    def test_activity_log_read_only_columns_pagination_50_and_filters(self):
        su = User.objects.create_superuser('log_admin', 'l@example.com', PW)
        donor = make_legacy_donor('9876566601', 'Logged Donor')
        for i in range(60):
            ActivityLog.objects.create(
                user=donor.user if i % 2 == 0 else su,
                action='bulk_ping' if i < 55 else 'special_filter_action',
                description=f'Entry #{i}',
            )
        c = Client()
        c.post('/admin-login/', {'username': 'log_admin', 'password': PW})
        # Dashboard has Activity Log + Admin Logout buttons
        dash = c.get('/staff/dashboard/')
        self.assertContains(dash, '/staff/activity-log/')
        self.assertContains(dash, '/admin-logout/')

        # Page 1 has 50 items, Page 2 has remaining items; POST refused (405)
        self.assertEqual(c.post('/staff/activity-log/').status_code, 405)
        p1 = c.get('/staff/activity-log/')
        self.assertEqual(p1.status_code, 200)
        self.assertEqual(len(p1.context['rows']), 50)
        self.assertContains(p1, 'User Type')
        self.assertContains(p1, 'Result')
        p2 = c.get('/staff/activity-log/?page=2')
        self.assertEqual(p2.status_code, 200)
        self.assertGreaterEqual(len(p2.context['rows']), 10)

        # Action + date filters
        today_s = date.today().isoformat()
        filtered = c.get(f'/staff/activity-log/?from_date={today_s}&to_date={today_s}&action=special_filter_action')
        self.assertEqual(len(filtered.context['rows']), 5)

    def test_activity_log_redacts_12_digit_ids_and_private_paths(self):
        su = User.objects.create_superuser('mask_admin', 'm@example.com', PW)
        ActivityLog.objects.create(
            user=su,
            action='sensitive_test',
            description='Checked 1234 5678 9012 id-proofs/donor-7/abc123.pdf and profile-photos/donor-7/def456.png',
        )
        c = Client()
        c.post('/admin-login/', {'username': 'mask_admin', 'password': PW})
        page = c.get('/staff/activity-log/')
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, '1234 5678 9012')
        self.assertNotContains(page, 'id-proofs/donor-7')
        self.assertNotContains(page, 'profile-photos/donor-7')
        self.assertContains(page, '[REDACTED-ID]')
        self.assertContains(page, '[REDACTED-PATH]')

    def test_emblem_and_favicons_rendered_across_pages_and_django_admin_en_and_ml(self):
        for lang in ('en', 'ml'):
            self.client.post('/set-language/', {'language': lang, 'next': '/'})
            for url in ('/', '/login/', '/register/', '/donors/', '/admin-login/'):
                resp = self.client.get(url)
                self.assertEqual(resp.status_code, 200, f'{lang} {url}')
                self.assertContains(resp, 'logo-emblem.png', msg_prefix=f'{lang} {url}')
                self.assertContains(resp, 'favicon-32.png', msg_prefix=f'{lang} {url}')
                self.assertContains(resp, 'favicon-180.png', msg_prefix=f'{lang} {url}')

        su = User.objects.create_superuser('dj_admin', 'd@example.com', PW)
        c = Client()
        c.post('/admin-login/', {'username': 'dj_admin', 'password': PW})
        adm = c.get('/admin/')
        self.assertEqual(adm.status_code, 200)
        self.assertContains(adm, 'logo-emblem.png')
        self.assertContains(adm, 'favicon-32.png')
        self.assertContains(adm, 'favicon-180.png')

    def test_login_as_admin_and_donor_switch_en_and_ml(self):
        self.client.post('/set-language/', {'language': 'en', 'next': '/login/'})
        login_en = self.client.get('/login/')
        self.assertContains(login_en, 'href="/admin-login/"')
        self.assertContains(login_en, 'Donor / Receiver')
        self.assertContains(login_en, 'Admin')

        adm_en = self.client.get('/admin-login/')
        self.assertContains(adm_en, 'href="/login/"')
        self.assertContains(adm_en, 'Donor / Receiver')
        self.assertContains(adm_en, 'Admin')

        self.client.post('/set-language/', {'language': 'ml', 'next': '/login/'})
        login_ml = self.client.get('/login/')
        self.assertContains(login_ml, 'href="/admin-login/"')
        self.assertContains(login_ml, 'ലോഗിൻ രീതി')
        self.assertContains(login_ml, 'ദാതാവ് / സ്വീകർത്താവ്')
        self.assertContains(login_ml, 'അഡ്മിൻ')

        adm_ml = self.client.get('/admin-login/')
        self.assertContains(adm_ml, 'href="/login/"')
        self.assertContains(adm_ml, 'ലോഗിൻ രീതി')
        self.assertContains(adm_ml, 'ദാതാവ് / സ്വീകർത്താവ്')

    def test_emblem_44x44_markup_and_no_large_emblem_en_and_ml(self):
        for lang in ('en', 'ml'):
            self.client.post('/set-language/', {'language': lang, 'next': '/'})
            for url in ('/', '/login/', '/register/', '/admin-login/'):
                resp = self.client.get(url)
                self.assertEqual(resp.status_code, 200, f'{lang} {url}')
                self.assertContains(resp, 'sj-brand-with-emblem', msg_prefix=f'{lang} {url}')
                self.assertContains(resp, 'width="44" height="44"', msg_prefix=f'{lang} {url}')
                self.assertNotContains(resp, 'sj-logo-emblem-lg', msg_prefix=f'{lang} {url}')

