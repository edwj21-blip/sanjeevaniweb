"""Views for Sanjeevani Blood Donor Platform."""
import json
import logging
import re
import secrets
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.paginator import Paginator
from django.db import IntegrityError, connection, transaction
from django.db.models import Count, Q
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponse, HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.utils import timezone, translation
from django.views.decorators.http import require_GET, require_POST

from . import eligibility
from .decorators import admin_required
from .device_auth import get_recognized_donor, issue_device_cookie, revoke_device_cookie
from .donor_files import _delete_quietly, apply_uploads, store_file
from .forms import (
    AdminLoginForm, ContactForm, DonationUpdateForm, DonorProfileEditForm, DonorRegistrationForm,
    DonorSearchForm, MobileLoginForm, NotificationSettingsForm, ReceiverSignupForm,
)
from .models import (
    BLOOD_GROUPS, KERALA_DISTRICTS, AbuseReport, ActivityLog, CallRecord,
    ContactMessage, DeviceToken, DonationRecord, DonorContactRequest, DonorProfile,
    EligibilitySettings, HospitalLocationDetails, LoginThrottle, Notification,
    PushSubscription, Reminder, VerificationAttempt,
)
from .ocr import verify_id_document
from .services import (
    build_navigation_url, build_whatsapp_message, build_whatsapp_url,
    create_notification, get_client_ip, log_activity, push_configured,
    record_donation, recalc_donor, refresh_due_donors, today,
)
from .storage import StorageError, get_storage, is_safe_path
from .translations import tr

logger = logging.getLogger(__name__)

OPEN_STATUSES = ('receiver_confirmed', 'donor_confirmed', 'hospital_selected')
CALL_PENDING_MINUTES = 30
MAX_LOGIN_ATTEMPTS = 5
LOGIN_LOCKOUT_MINUTES = 15
SEARCH_RATE_LIMIT_PER_MIN = 60
REGISTER_RATE_LIMIT_PER_WINDOW = 20
REGISTER_RATE_WINDOW_SECONDS = 600
UPLOAD_RATE_LIMIT_PER_MIN = 20


class _UploadTransactionAbort(Exception):
    """Raised inside transaction.atomic() when required file storage fails."""


def _generate_registration_code():
    prefix = timezone.localdate().strftime('%Y%m%d')
    for _ in range(10):
        code = f'SJ-{prefix}-{secrets.token_hex(3).upper()}'
        if not DonorProfile.objects.filter(registration_code=code).exists():
            return code
    return f'SJ-{prefix}-{secrets.token_hex(5).upper()}'


def get_donor(user):
    try:
        return user.donor_profile
    except DonorProfile.DoesNotExist:
        return None


def json_error(message, status=400):
    return JsonResponse({'ok': False, 'error': message}, status=status)


def health_check(request):
    """Health check endpoint verifying database connectivity."""
    try:
        with connection.cursor() as cursor:
            cursor.execute('SELECT 1')
            cursor.fetchone()
        return JsonResponse({'status': 'ok', 'database': 'ok'})
    except Exception as exc:  # noqa: BLE001
        logger.exception('Health check database failure: %s', exc)
        return JsonResponse({'status': 'error', 'database': 'unavailable'}, status=503)


# ─────────────────────────── HOME ───────────────────────────
def home(request):
    refresh_due_donors()
    searchable = DonorProfile.objects.searchable()
    ctx = {
        'blood_groups': [b for b, _ in BLOOD_GROUPS],
        'stat_total': searchable.count(),
        'stat_available': searchable.filter(is_available=True).count(),
        'stat_unavailable': searchable.filter(is_available=False).count(),
        'stat_districts': searchable.order_by().values('district').distinct().count(),
        'stat_confirmed': DonorContactRequest.objects.filter(
            status__in=('donor_confirmed', 'hospital_selected', 'location_sent')
        ).count(),
        'recent_donors': searchable.select_related('user').order_by('-created_at')[:6],
        'districts': KERALA_DISTRICTS,
        'district_counts': dict(searchable.order_by().values_list('district').annotate(n=Count('id'))),
    }
    return render(request, 'home.html', ctx)


def set_language_view(request):
    lang = request.POST.get('language', 'en')
    if lang not in dict(settings.LANGUAGES):
        lang = 'en'
    next_url = request.POST.get('next') or '/'
    if not next_url.startswith('/') or next_url.startswith('//'):
        next_url = '/'
    translation.activate(lang)
    response = redirect(next_url)
    response.set_cookie(
        settings.LANGUAGE_COOKIE_NAME,
        lang,
        max_age=365 * 86400,
        samesite='Lax',
        secure=not settings.DEBUG,
    )
    return response


# ─────────────────────────── AUTH ───────────────────────────
def donor_register(request):
    """One-time donor registration with mandatory 18+ DOB check, private photo & ID upload,
    explicit document-reading consent, local OCR name/DOB matching, and atomic rollback on failure."""
    if request.user.is_authenticated and get_donor(request.user):
        return redirect('core:donor_dashboard')

    ip = get_client_ip(request) or 'anon'
    if request.method == 'POST':
        reg_key = f'reg_rate:{ip}'
        hits = cache.get(reg_key, 0) + 1
        cache.set(reg_key, hits, timeout=REGISTER_RATE_WINDOW_SECONDS)
        if hits > REGISTER_RATE_LIMIT_PER_WINDOW:
            log_activity(None, 'register_rate_limited', f'IP={ip}', request)
            return render(request, 'auth/register.html', {
                'form': DonorRegistrationForm(),
                'adult_cutoff': eligibility.adult_cutoff(today()).isoformat(),
                'today': today().isoformat(),
                'rate_limited': True,
            }, status=429)

    form = DonorRegistrationForm(request.POST or None, request.FILES or None)
    if request.method == 'POST' and form.is_valid():
        d = form.cleaned_data
        now = timezone.now()
        ocr_res = verify_id_document(
            d['id_proof'],
            d['full_name'],
            d['date_of_birth'],
            on_date=today(),
        )
        if not ocr_res.matched:
            VerificationAttempt.objects.create(
                outcome=ocr_res.status,
                reason_code=ocr_res.reason_code,
                reason_message=ocr_res.message[:255],
                ip_address=ip if ip != 'anon' else None,
            )
            log_activity(None, 'register_ocr_rejected', f'reason={ocr_res.reason_code}', request)
            form.add_error('id_proof', ocr_res.message)
        else:
            parts = d['full_name'].strip().split(' ', 1)
            reg_code = _generate_registration_code()
            donor = None
            user = None
            try:
                with transaction.atomic():
                    user = User.objects.create_user(
                        username=d['mobile'], password=d['password'], email=d.get('email', ''),
                        first_name=parts[0], last_name=parts[1] if len(parts) > 1 else '',
                    )
                    donor = DonorProfile.objects.create(
                        user=user,
                        mobile=d['mobile'],
                        date_of_birth=d['date_of_birth'],
                        blood_group=d['blood_group'],
                        district=d['district'],
                        locality=d['locality'],
                        address=d.get('address', ''),
                        donation_history_choice=d.get('donation_history_choice', 'first_time'),
                        voluntary_available=True,   # legacy column, ignored by automatic calculation
                        is_available=False,         # derived by recalc_donor() below
                        share_contact=True,
                        health_declaration=d['health_declaration'],
                        show_in_directory=d['show_in_directory'],
                        show_last_donation_date=d['show_last_donation_date'],
                        registration_code=reg_code,
                        verification_status='MATCHED',
                        verification_result='Details matched',
                        verification_reason='matched',
                        verification_checked_at=now,
                        verification_consent_at=now,
                    )
                    if d.get('donation_history_choice') == 'previously_donated' and d.get('last_donation_date'):
                        record_donation(
                            donor,
                            d['last_donation_date'],
                            d.get('last_donation_type') or 'whole_blood',
                            source='registration',
                        )
                    else:
                        recalc_donor(donor)

                    photo_ok = store_file(donor, 'photo', d['profile_photo'])
                    id_ok = store_file(donor, 'id', d['id_proof']) if photo_ok else False
                    if not (photo_ok and id_ok):
                        storage = get_storage()
                        if storage is not None:
                            _delete_quietly(storage, donor.profile_photo_path)
                            _delete_quietly(storage, donor.id_proof_path)
                        raise _UploadTransactionAbort()
            except IntegrityError:
                form.add_error('mobile', tr('This mobile number is already registered.'))
            except _UploadTransactionAbort:
                VerificationAttempt.objects.create(
                    outcome='UPLOAD_FAILED',
                    reason_code='upload_failed',
                    reason_message='Private file upload failed during registration.',
                    ip_address=ip if ip != 'anon' else None,
                )
                log_activity(None, 'register_upload_failed', 'Upload failed; transaction rolled back', request)
                form.add_error(
                    None,
                    tr('Your files could not be uploaded securely, so registration was not completed. Please try again.'),
                )
            else:
                donor.refresh_from_db()
                VerificationAttempt.objects.create(
                    donor=donor,
                    registration_code=donor.registration_code,
                    outcome='MATCHED',
                    reason_code='matched',
                    reason_message='Details matched',
                    ip_address=ip if ip != 'anon' else None,
                )
                login(request, user)
                log_activity(
                    user, 'register',
                    f'Donor registered code={donor.registration_code} status={"available" if donor.is_available else "unavailable"}',
                    request,
                )
                request.session['last_registration_code'] = donor.registration_code
                messages.success(
                    request,
                    tr('Details matched. Registration complete!'),
                )
                response = redirect('core:registration_success')
                return issue_device_cookie(response, donor, request)

    return render(request, 'auth/register.html', {
        'form': form,
        'adult_cutoff': eligibility.adult_cutoff(today()).isoformat(),
        'today': today().isoformat(),
        'rate_limited': False,
    })


def registration_success(request):
    """Display confirmation status ('Details matched') and unique registration ID (no certificate)."""
    donor = get_donor(request.user) if request.user.is_authenticated else None
    if not donor:
        donor = get_recognized_donor(request)
    if not donor or donor.verification_status != 'MATCHED':
        return redirect('core:register')
    return render(request, 'auth/registration_success.html', {
        'donor': donor,
    })


def receiver_signup(request):
    """Light account for people who need blood without registering as a donor."""
    if request.user.is_authenticated:
        return redirect('core:home')
    form = ReceiverSignupForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        d = form.cleaned_data
        parts = d['full_name'].strip().split(' ', 1)
        user = User.objects.create_user(
            username=d['mobile'], password=d['password'],
            first_name=parts[0], last_name=parts[1] if len(parts) > 1 else '',
        )
        login(request, user)
        log_activity(user, 'receiver_signup', 'Receiver account created', request)
        messages.success(request, tr('Account created. You can now search for donors.'))
        return redirect('core:donor_directory')
    return render(request, 'auth/signup.html', {'form': form})


def _safe_next(request):
    nxt = request.GET.get('next') or request.POST.get('next') or ''
    return nxt if nxt.startswith('/') and not nxt.startswith('//') else ''


def donor_login(request):
    if request.user.is_authenticated:
        return redirect('core:home')
    form = MobileLoginForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        mobile = form.cleaned_data['mobile'].strip()
        ip = get_client_ip(request)
        now = timezone.now()
        throttle, _ = LoginThrottle.objects.get_or_create(identifier=mobile, ip_address=ip)
        if throttle.locked_until and throttle.locked_until > now:
            log_activity(None, 'login_throttled', f'Blocked throttled login for {mobile}', request)
            messages.error(request, tr('Too many failed login attempts. Please try again after 15 minutes.'))
            return render(request, 'auth/login.html', {'form': form, 'next': _safe_next(request)})

        user = authenticate(request, username=mobile, password=form.cleaned_data['password'])
        if user and user.is_active and not (user.is_staff or user.is_superuser):
            LoginThrottle.objects.filter(pk=throttle.pk).update(failed_attempts=0, locked_until=None)
            login(request, user)
            log_activity(user, 'login', '', request)
            nxt = _safe_next(request)
            if nxt:
                response = redirect(nxt)
            else:
                response = redirect('core:donor_dashboard' if get_donor(user) else 'core:donor_directory')
            donor = get_donor(user)
            if donor and donor.is_directory_verified and not get_recognized_donor(request):
                issue_device_cookie(response, donor, request)
            return response

        # Check if user exists but was disabled by admin (do not reveal staff accounts on /login/)
        existing_user = User.objects.filter(username=mobile).first()
        if existing_user and not existing_user.is_active and not (existing_user.is_staff or existing_user.is_superuser):
            messages.error(request, tr('This account has been disabled by an administrator.'))
            log_activity(existing_user, 'login_disabled_attempt', 'Attempted login to disabled account', request)
            return render(request, 'auth/login.html', {'form': form, 'next': _safe_next(request)})

        new_count = throttle.failed_attempts + 1
        lock_until = now + timedelta(minutes=LOGIN_LOCKOUT_MINUTES) if new_count >= MAX_LOGIN_ATTEMPTS else None
        LoginThrottle.objects.filter(pk=throttle.pk).update(failed_attempts=new_count, locked_until=lock_until)
        if lock_until:
            log_activity(None, 'login_locked', f'Account login throttled after {new_count} failures for {mobile}', request)
            messages.error(request, tr('Too many failed login attempts. Please try again after 15 minutes.'))
        else:
            log_activity(None, 'login_failed', f'Failed login for {mobile}', request)
            messages.error(request, tr('Invalid mobile number or password.'))
    return render(request, 'auth/login.html', {'form': form, 'next': _safe_next(request)})


def donor_logout(request):
    if request.user.is_authenticated:
        log_activity(request.user, 'logout', '', request)
    logout(request)
    messages.info(request, tr('You have been logged out.'))
    return redirect('core:home')


def admin_login_view(request):
    """Dedicated admin login (/admin-login/). Staff/superuser only, 30-min session,
    per-username and per-IP brute-force lock via LoginThrottle."""
    if request.user.is_authenticated and request.user.is_active and (request.user.is_staff or request.user.is_superuser):
        return redirect(_safe_next(request) or 'core:admin_dashboard')

    form = AdminLoginForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        username = form.cleaned_data['username'].strip()
        password = form.cleaned_data['password']
        ip = get_client_ip(request) or '0.0.0.0'
        now = timezone.now()

        user_key = f'admin_user:{username.lower()[:120]}'
        user_throttle, _ = LoginThrottle.objects.get_or_create(identifier=user_key, ip_address='0.0.0.0')
        ip_throttle, _ = LoginThrottle.objects.get_or_create(identifier='admin_ip', ip_address=ip)

        locked = (
            (user_throttle.locked_until and user_throttle.locked_until > now)
            or (ip_throttle.locked_until and ip_throttle.locked_until > now)
        )
        if locked:
            log_activity(None, 'admin_login_locked', 'Admin login blocked while locked', request)
            messages.error(request, tr('Too many failed login attempts. Please try again after 15 minutes.'))
            return render(request, 'auth/admin_login.html', {'form': form, 'next': _safe_next(request)})

        user = authenticate(request, username=username, password=password)
        if user and user.is_active and (user.is_staff or user.is_superuser):
            LoginThrottle.objects.filter(pk__in=[user_throttle.pk, ip_throttle.pk]).update(
                failed_attempts=0, locked_until=None
            )
            login(request, user)
            request.session.set_expiry(getattr(settings, 'ADMIN_SESSION_AGE_SECONDS', 1800))
            log_activity(user, 'admin_login', 'Admin session started', request)
            return redirect(_safe_next(request) or 'core:admin_dashboard')

        locked_now = False
        for th in (user_throttle, ip_throttle):
            new_count = th.failed_attempts + 1
            lock_until = now + timedelta(minutes=LOGIN_LOCKOUT_MINUTES) if new_count >= MAX_LOGIN_ATTEMPTS else None
            LoginThrottle.objects.filter(pk=th.pk).update(failed_attempts=new_count, locked_until=lock_until)
            if lock_until:
                locked_now = True

        if locked_now:
            log_activity(None, 'admin_login_locked', 'Admin login locked after 5 failed attempts', request)
            messages.error(request, tr('Too many failed login attempts. Please try again after 15 minutes.'))
        else:
            log_activity(None, 'admin_login_failed', 'Failed admin login attempt', request)
            messages.error(request, tr('Invalid credentials'))

    return render(request, 'auth/admin_login.html', {'form': form, 'next': _safe_next(request)})


@admin_required
@require_POST
def admin_logout_view(request):
    """Separate admin logout returning to /admin-login/."""
    log_activity(request.user, 'admin_logout', 'Admin logged out', request)
    logout(request)
    messages.info(request, tr('Admin logged out.'))
    return redirect('core:admin_login')


@require_POST
def revoke_device(request):
    """Revoke this browser's same-device recognition token and delete the cookie."""
    donor = get_recognized_donor(request)
    if donor:
        log_activity(donor.user, 'device_revoked', f'donor={donor.id}', request)
    target = 'core:donor_dashboard' if request.user.is_authenticated and get_donor(request.user) else 'core:home'
    response = redirect(target)
    revoke_device_cookie(request, response)
    messages.info(request, tr('Device recognition has been revoked for this browser.'))
    return response


# ─────────────────────────── FIND BLOOD ───────────────────────────
def donor_directory(request):
    """Public search with rate-limit protection against bulk donor extraction."""
    ip = get_client_ip(request) or 'anon'
    rate_key = f'search_rate:{ip}'
    hits = cache.get(rate_key, 0) + 1
    cache.set(rate_key, hits, timeout=60)
    if hits > SEARCH_RATE_LIMIT_PER_MIN:
        log_activity(request.user if request.user.is_authenticated else None, 'search_rate_limited', f'IP={ip}', request)
        return render(request, 'donors/directory.html', {
            'form': DonorSearchForm(),
            'page': Paginator([], 12).get_page(1),
            'total': 0,
            'querystring': '',
            'rate_limited': True,
        }, status=429)

    refresh_due_donors()
    form = DonorSearchForm(request.GET or None)
    donors = DonorProfile.objects.searchable().select_related('user')
    if form.is_valid():
        c = form.cleaned_data
        if c['blood_group']:
            donors = donors.filter(blood_group=c['blood_group'])
        if c['district']:
            donors = donors.filter(district=c['district'])
        if c['locality']:
            donors = donors.filter(locality__icontains=c['locality'])
        if c['name']:
            q = c['name']
            donors = donors.filter(Q(user__first_name__icontains=q) | Q(user__last_name__icontains=q))
        if c['availability'] == 'available':
            donors = donors.filter(is_available=True)
        elif c['availability'] == 'unavailable':
            donors = donors.filter(is_available=False)
    donors = donors.order_by('-is_available', 'user__first_name', 'id')
    page = Paginator(donors, 12).get_page(request.GET.get('page'))
    params = request.GET.copy()
    params.pop('page', None)
    return render(request, 'donors/directory.html', {
        'form': form, 'page': page, 'total': page.paginator.count,
        'querystring': params.urlencode(), 'rate_limited': False,
    })


def donor_detail(request, donor_id):
    get_object_or_404(DonorProfile.objects.searchable(), id=donor_id)
    return redirect('core:donor_directory')


# ─────────────── CALL → OUTCOME → CONFIRMATION → HOSPITAL (JSON) ───────────────
@login_required
@require_POST
def api_call_start(request, donor_id):
    """Receiver pressed Call Now. Records a CallRecord and returns tel: URI.
    No DonorContactRequest (confirmation request) is created until verbal agreement is submitted."""
    donor = get_object_or_404(DonorProfile.objects.searchable(), id=donor_id)
    refresh_due_donors()
    donor.refresh_from_db()
    if donor.user_id == request.user.id:
        return json_error(tr('You cannot call yourself.'), 400)
    if not donor.is_available:
        return json_error(tr('This donor is currently unavailable.'), 409)
    if not donor.share_contact:
        return json_error(tr('This donor has not agreed to be contacted.'), 403)

    existing_req = DonorContactRequest.objects.filter(
        receiver=request.user, donor_profile=donor, status__in=OPEN_STATUSES
    ).first()
    if existing_req:
        return JsonResponse({
            'ok': True,
            'duplicate': True,
            'status': existing_req.status,
            'request_id': existing_req.id,
            'tel': f'tel:+91{donor.mobile}',
        })

    since = timezone.now() - timedelta(hours=24)
    if CallRecord.objects.filter(receiver=request.user, created_at__gte=since).count() >= 20:
        log_activity(request.user, 'call_limit_reached', f'donor={donor.id}', request)
        return json_error(tr('Too many requests today. Please try again later.'), 429)

    # Reuse an open initiated CallRecord or create a fresh one
    call = CallRecord.objects.filter(
        receiver=request.user, donor_profile=donor, status='initiated',
        created_at__gte=timezone.now() - timedelta(minutes=CALL_PENDING_MINUTES),
    ).first()
    if not call:
        call = CallRecord.objects.create(receiver=request.user, donor_profile=donor, status='initiated')
    log_activity(request.user, 'call_start', f'donor={donor.id}, call={call.id}', request)
    return JsonResponse({
        'ok': True,
        'duplicate': False,
        'status': call.status,
        'call_id': call.id,
        'request_id': call.id,
        'tel': f'tel:+91{donor.mobile}',
    })


@login_required
@require_POST
def api_call_outcome(request, call_id):
    """Receiver records one of the 5 call outcomes.
    ONLY 'verbally_agreed' creates a pending DonorContactRequest for the donor."""
    call = get_object_or_404(CallRecord.objects.select_related('donor_profile'), id=call_id, receiver=request.user)
    if not (call.donor_profile.is_active and call.donor_profile.is_directory_verified):
        return json_error(tr('This donor is not eligible for requests.'), 403)
    outcome = request.POST.get('outcome', '').strip()
    if not outcome and 'connected' in request.POST:
        outcome = 'verbally_agreed' if request.POST.get('connected') == 'yes' else 'not_connected'

    valid_outcomes = {code for code, _ in CallRecord.OUTCOME_CHOICES}
    if outcome not in valid_outcomes:
        return json_error(tr('Please select a valid call outcome.'), 400)

    now = timezone.now()
    with transaction.atomic():
        updated = CallRecord.objects.filter(pk=call.pk, status='initiated').update(
            status='recorded', outcome=outcome, outcome_at=now
        )
        if not updated:
            call.refresh_from_db()
            existing_req = getattr(call, 'confirmation_request', None)
            return JsonResponse({
                'ok': True,
                'outcome': call.outcome,
                'duplicate': True,
                'confirmation_created': bool(existing_req),
                'request_id': existing_req.id if existing_req else None,
            })

        req_obj = None
        if outcome == 'verbally_agreed':
            req_obj = DonorContactRequest.objects.create(
                call_record=call,
                receiver=request.user,
                donor_profile=call.donor_profile,
                status='receiver_confirmed',
                receiver_confirmed_call=True,
                receiver_confirmed_at=now,
            )
            create_notification(
                call.donor_profile.user,
                tr('Blood Donation Request'),
                tr('Someone has contacted you regarding blood donation. Are you willing to donate?'),
                'donor_request',
                req_obj,
            )

    log_activity(request.user, 'call_outcome', f'call={call.id}, outcome={outcome}', request)
    return JsonResponse({
        'ok': True,
        'outcome': outcome,
        'duplicate': False,
        'confirmation_created': bool(req_obj),
        'request_id': req_obj.id if req_obj else None,
        'can_retry': outcome in ('call_later', 'not_connected'),
    })


@login_required
@require_POST
def api_respond(request, request_id):
    """Donor accepts or declines inside the website. Only one response is ever stored."""
    donor = get_donor(request.user)
    req = get_object_or_404(DonorContactRequest, id=request_id, donor_profile=donor) if donor else None
    if not req or not donor.is_active or not donor.is_directory_verified:
        return json_error('Forbidden', 403)
    action = request.POST.get('action')
    if action not in ('accept', 'decline'):
        return json_error('Invalid action')
    if action == 'accept' and not donor.is_available:
        return json_error(tr('You are currently unavailable, so you cannot accept this request.'), 409)

    new_status = 'donor_confirmed' if action == 'accept' else 'donor_declined'
    updated = DonorContactRequest.objects.filter(
        pk=req.pk, status='receiver_confirmed', donor_responded=False,
    ).update(status=new_status, donor_responded=True, donor_response_at=timezone.now())
    if not updated:
        return json_error(tr('This request has already been answered.'), 409)

    if action == 'accept':
        create_notification(
            req.receiver, tr('Donor confirmed'),
            tr('The donor is willing to donate blood. Your request has been confirmed.'),
            'donor_confirmed', req,
        )
    else:
        create_notification(
            req.receiver, tr('Donor unavailable'),
            tr('Sorry, this donor is currently unavailable.'), 'donor_declined', req,
        )
    log_activity(request.user, f'donor_{action}', f'request={req.id}', request)
    return JsonResponse({'ok': True, 'status': new_status})


@login_required
@require_POST
def api_ack(request, request_id):
    req = get_object_or_404(DonorContactRequest, id=request_id, receiver=request.user)
    DonorContactRequest.objects.filter(pk=req.pk).update(receiver_ack=True)
    return JsonResponse({'ok': True})


@login_required
@require_GET
def api_poll(request):
    """Polled by the page every few seconds; everything comes from the database."""
    now = timezone.now()
    CallRecord.objects.filter(
        status='initiated', created_at__lt=now - timedelta(minutes=CALL_PENDING_MINUTES),
    ).update(status='expired')
    DonorContactRequest.objects.filter(
        status='initiated', created_at__lt=now - timedelta(minutes=CALL_PENDING_MINUTES),
    ).update(status='expired')
    # A confirmation request the donor never answered for 3 days is closed
    DonorContactRequest.objects.filter(
        status='receiver_confirmed', donor_responded=False, created_at__lt=now - timedelta(days=3),
    ).update(status='expired')

    data = {
        'unread': Notification.objects.filter(user=request.user, is_read=False).count(),
        'donor_requests': [],
        'receiver_updates': [],
        'call_pending': None,
    }
    donor = get_donor(request.user)
    if donor:
        for r in DonorContactRequest.objects.filter(
            donor_profile=donor, status='receiver_confirmed', donor_responded=False
        ).select_related('receiver').order_by('created_at'):
            data['donor_requests'].append({
                'id': r.id,
                'can_accept': donor.is_available,
                'receiver_name': r.receiver.get_full_name() or r.receiver.username,
                'created_at': r.created_at.strftime('%d %b %Y, %I:%M %p'),
            })

    for r in DonorContactRequest.objects.filter(
        receiver=request.user, status__in=('donor_confirmed', 'donor_declined'), receiver_ack=False
    ).select_related('donor_profile__user').order_by('created_at'):
        item = {'id': r.id, 'status': r.status}
        if r.status == 'donor_confirmed':
            dp = r.donor_profile
            item.update(
                name=dp.get_display_name(),
                blood_group=dp.blood_group,
                locality=dp.locality,
                district=tr(dp.get_district_display()),
                mobile=dp.mobile,
                hospital_url=f'/hospital/{r.id}/',
            )
        data['receiver_updates'].append(item)

    pending = CallRecord.objects.filter(
        receiver=request.user, status='initiated',
        created_at__gte=now - timedelta(minutes=CALL_PENDING_MINUTES),
    ).select_related('donor_profile__user').order_by('-created_at').first()
    if pending:
        data['call_pending'] = {
            'id': pending.id,
            'donor_id': pending.donor_profile_id,
            'name': pending.donor_profile.get_display_name(),
        }
    return JsonResponse(data)


# ─────────────────────────── HOSPITAL (GOOGLE MAPS) ───────────────────────────
def _receiver_request(request, request_id, statuses):
    req = get_object_or_404(DonorContactRequest, id=request_id, receiver=request.user)
    if req.status not in statuses:
        return req, False
    return req, True


@login_required
def hospital_select(request, request_id):
    req, ok = _receiver_request(request, request_id, ('donor_confirmed', 'hospital_selected', 'location_sent'))
    if not ok:
        messages.warning(request, tr('The donor has not confirmed this request yet.'))
        return redirect('core:receiver_dashboard')
    hospital = getattr(req, 'hospital_location', None)
    return render(request, 'donors/hospital_select.html', {
        'req': req, 'hospital': hospital,
        'maps_key': settings.GOOGLE_MAPS_API_KEY,
    })


@login_required
@require_POST
def api_hospital_save(request, request_id):
    req, ok = _receiver_request(request, request_id, ('donor_confirmed', 'hospital_selected', 'location_sent'))
    if not ok:
        return json_error('Forbidden', 403)
    try:
        body = json.loads(request.body.decode('utf-8'))
        name = str(body.get('name', '')).strip()[:200]
        address = str(body.get('address', '')).strip()[:1000]
        place_id = str(body.get('place_id', '')).strip()[:300]
        lat = Decimal(str(body.get('lat'))).quantize(Decimal('0.000001'))
        lng = Decimal(str(body.get('lng'))).quantize(Decimal('0.000001'))
    except (ValueError, InvalidOperation, TypeError):
        return json_error(tr('Invalid hospital details.'))
    if not name or not address or not (Decimal(-90) <= lat <= Decimal(90)) or not (Decimal(-180) <= lng <= Decimal(180)):
        return json_error(tr('Please provide the hospital name, address and a valid location.'))

    url = build_navigation_url(lat, lng, place_id)
    HospitalLocationDetails.objects.update_or_create(
        contact_request=req,
        defaults=dict(
            hospital_name=name, full_address=address, latitude=lat, longitude=lng,
            place_id=place_id, google_maps_link=url, district=req.donor_profile.district,
        ),
    )
    if req.status == 'donor_confirmed':
        DonorContactRequest.objects.filter(pk=req.pk, status='donor_confirmed').update(
            status='hospital_selected', receiver_ack=True
        )
    log_activity(request.user, 'hospital_selected', f'request={req.id}, hospital={name}', request)
    return JsonResponse({'ok': True, 'redirect': f'/hospital/{req.id}/share/'})


@login_required
def hospital_share(request, request_id):
    req, ok = _receiver_request(request, request_id, ('hospital_selected', 'location_sent'))
    hospital = getattr(req, 'hospital_location', None) if ok else None
    if not hospital:
        return redirect('core:hospital_select', request_id=req.id)
    lang = translation.get_language() or 'en'
    return render(request, 'donors/hospital_share.html', {
        'req': req,
        'hospital': hospital,
        'whatsapp_url': build_whatsapp_url(req.donor_profile.mobile, hospital, lang=lang),
        'whatsapp_preview': build_whatsapp_message(hospital, lang=lang),
    })


@login_required
@require_POST
def mark_location_sent(request, request_id):
    """Called when the receiver opens WhatsApp Click-to-Chat (they still press Send)."""
    req = get_object_or_404(DonorContactRequest, id=request_id, receiver=request.user)
    if req.status == 'hospital_selected':
        DonorContactRequest.objects.filter(pk=req.pk, status='hospital_selected').update(
            status='location_sent', location_whatsapp_opened=True, location_whatsapp_opened_at=timezone.now()
        )
        create_notification(
            req.donor_profile.user, tr('Hospital location shared'),
            tr('The receiver has shared the hospital location with you on WhatsApp.'),
            'location_shared', req,
        )
        log_activity(request.user, 'whatsapp_location_opened', f'request={req.id}', request)
    return JsonResponse({'ok': True})


# ─────────────────────────── PRIVATE UPLOADS ───────────────────────────
UPLOAD_MESSAGES = {
    'photo': 'Profile photo uploaded.',
    'photo_removed': 'Profile photo removed.',
    'id': 'ID document uploaded securely.',
    'id_removed': 'ID document removed.',
}
UPLOAD_FAILURES = {
    'photo': 'Your profile photo could not be uploaded. Please try again.',
    'photo_removed': 'Your profile photo could not be removed. Please try again.',
    'id': 'Your ID document could not be uploaded. Please try again.',
    'id_removed': 'Your ID document could not be removed. Please try again.',
}


def _handle_uploads(request, donor, cleaned):
    """Store the validated optional uploads and report each outcome. Returns True if any failed.
    Upload problems never undo the registration / profile changes that were already saved."""
    done, failed = apply_uploads(
        donor,
        photo=cleaned.get('profile_photo'), id_proof=cleaned.get('id_proof'),
        remove_photo=cleaned.get('remove_profile_photo', False),
        remove_id=cleaned.get('remove_id_proof', False),
    )
    for label in done:
        messages.success(request, tr(UPLOAD_MESSAGES[label]))
        log_activity(request.user, f'upload_{label}', f'donor={donor.id}', request)
    for label in failed:
        messages.error(request, tr(UPLOAD_FAILURES[label]))
    return bool(failed)


_EXT_MIME = {'jpg': 'image/jpeg', 'png': 'image/png', 'webp': 'image/webp', 'pdf': 'application/pdf'}


def _serve_private_file(path):
    """
    Hand an AUTHORISED user a private file. Callers must have checked permission first.
    Supabase: 302 to a signed URL that expires in SIGNED_URL_TTL_SECONDS.
    Local dev: stream the bytes. Never cacheable, never indexable.
    """
    storage = get_storage()
    if not path or not is_safe_path(path) or storage is None:
        raise Http404
    try:
        if storage.supports_signed_urls:
            response = HttpResponseRedirect(storage.signed_url(path))
        else:
            response = HttpResponse(storage.read(path),
                                    content_type=_EXT_MIME.get(path.rsplit('.', 1)[-1], 'application/octet-stream'))
    except StorageError:
        raise Http404 from None
    response['Cache-Control'] = 'no-store, private, max-age=0'
    response['Referrer-Policy'] = 'no-referrer'
    response['X-Robots-Tag'] = 'noindex, nofollow'
    response['Content-Disposition'] = 'inline'
    return response


@login_required
@require_GET
def my_profile_photo(request):
    donor = get_donor(request.user)
    if not donor or not donor.profile_photo_path:
        raise Http404
    return _serve_private_file(donor.profile_photo_path)


@login_required
@require_GET
def my_id_proof(request):
    """A donor can only ever open THEIR OWN document (it is looked up from the session user)."""
    donor = get_donor(request.user)
    if not donor or not donor.id_proof_path:
        raise Http404
    return _serve_private_file(donor.id_proof_path)


def _require_donor_view_permission(request):
    if not request.user.has_perm('core.view_donorprofile'):
        raise PermissionDenied


@admin_required
@require_GET
def staff_donor_photo(request, donor_id):
    _require_donor_view_permission(request)
    donor = get_object_or_404(DonorProfile, id=donor_id)
    if not donor.profile_photo_path:
        raise Http404
    return _serve_private_file(donor.profile_photo_path)


@admin_required
@require_GET
def staff_donor_id_proof(request, donor_id):
    """Administrators with permission to view donors only; every access is audit-logged."""
    _require_donor_view_permission(request)
    donor = get_object_or_404(DonorProfile, id=donor_id)
    if not donor.id_proof_path:
        raise Http404
    log_activity(request.user, 'admin_view_id_proof', f'donor={donor.id}', request)
    return _serve_private_file(donor.id_proof_path)


# ─────────────────────────── DONOR PROFILE ───────────────────────────
@login_required
def donor_dashboard(request):
    donor = get_donor(request.user)
    if not donor:
        return redirect('core:receiver_dashboard')
    refresh_due_donors()
    donor.refresh_from_db()
    cfg = EligibilitySettings.load()
    eval_res = recalc_donor(donor)
    pending_requests = (
        DonorContactRequest.objects.filter(
            donor_profile=donor, status='receiver_confirmed', donor_responded=False
        ).select_related('receiver').order_by('-created_at')
    )
    recent_notifications = Notification.objects.filter(user=request.user).order_by('-created_at')[:5]
    return render(request, 'dashboard/donor.html', {
        'donor': donor,
        'history': donor.donations.filter(status='completed')[:5],
        'cfg': cfg,
        'eligibility_reason': eval_res['reason'],
        'needs_dob': donor.date_of_birth is None,
        'next_reminder': donor.reminders.filter(status='pending').first(),
        'pending_requests': pending_requests,
        'recent_notifications': recent_notifications,
        'active_device_tokens': donor.device_tokens.filter(is_revoked=False).count(),
    })


@login_required
@require_POST
def donor_toggle_availability(request):
    """Retired: availability is now calculated automatically from donation history.
    The URL is kept so old bookmarks / open pages do not 404; it changes nothing."""
    messages.info(request, tr('Availability is now updated automatically from your donation history.'))
    return redirect('core:donor_dashboard' if get_donor(request.user) else 'core:home')


@login_required
def donation_update(request):
    donor = get_donor(request.user)
    if not donor:
        return redirect('core:register')
    if not donor.date_of_birth:
        messages.warning(request, tr('Please add your date of birth first.'))
        return redirect('core:edit_profile')
    form = DonationUpdateForm(request.POST or None, donor=donor)
    if request.method == 'POST' and form.is_valid():
        try:
            record_donation(donor, form.cleaned_data['donation_date'], form.cleaned_data['donation_type'])
        except IntegrityError:
            form.add_error('donation_date', tr('A donation is already recorded for this date.'))
        else:
            donor.refresh_from_db()
            log_activity(request.user, 'donation_recorded', f'date={form.cleaned_data["donation_date"]}', request)
            messages.success(request, tr('Donation saved. Your status is now Unavailable until your next eligible date.'))
            return redirect('core:donor_dashboard')
    return render(request, 'dashboard/donation_update.html', {'form': form, 'donor': donor, 'today': today().isoformat()})


@login_required
def donation_history(request):
    donor = get_donor(request.user)
    if not donor:
        return redirect('core:register')
    return render(request, 'dashboard/donation_history.html', {
        'donor': donor, 'records': donor.donations.filter(status='completed')})


@login_required
def edit_profile(request):
    donor = get_donor(request.user)
    if not donor:
        return redirect('core:register')
    ip = get_client_ip(request) or 'anon'
    if request.method == 'POST' and request.FILES:
        ukey = f'upload_rate:{ip}'
        uhits = cache.get(ukey, 0) + 1
        cache.set(ukey, uhits, timeout=60)
        if uhits > UPLOAD_RATE_LIMIT_PER_MIN:
            log_activity(request.user, 'upload_rate_limited', f'IP={ip}', request)
            messages.error(request, tr('Too many file upload requests. Please wait a minute and try again.'))
            return render(request, 'dashboard/edit_profile.html', {
                'form': DonorProfileEditForm(instance=donor),
                'donor': donor,
                'adult_cutoff': eligibility.adult_cutoff(today()).isoformat(),
                'today': today().isoformat(),
            }, status=429)

    form = DonorProfileEditForm(request.POST or None, request.FILES or None, instance=donor)
    if request.method == 'POST' and form.is_valid():
        cleaned = form.cleaned_data
        ocr_res = None
        if cleaned.get('id_proof') is not None:
            ocr_res = verify_id_document(
                cleaned['id_proof'],
                cleaned['full_name'],
                cleaned['date_of_birth'],
                on_date=today(),
            )
            if not ocr_res.matched:
                VerificationAttempt.objects.create(
                    donor=donor,
                    registration_code=donor.registration_code or '',
                    outcome=ocr_res.status,
                    reason_code=ocr_res.reason_code,
                    reason_message=ocr_res.message[:255],
                    ip_address=ip if ip != 'anon' else None,
                )
                form.add_error('id_proof', ocr_res.message)
                return render(request, 'dashboard/edit_profile.html', {
                    'form': form, 'donor': donor,
                    'adult_cutoff': eligibility.adult_cutoff(today()).isoformat(),
                    'today': today().isoformat(),
                })

        with transaction.atomic():
            obj = form.save()
            name = cleaned['full_name'].strip().split(' ', 1)
            request.user.first_name = name[0]
            request.user.last_name = name[1] if len(name) > 1 else ''
            request.user.save()
            if ocr_res and ocr_res.matched:
                now = timezone.now()
                obj.verification_status = 'MATCHED'
                obj.verification_result = 'Details matched'
                obj.verification_reason = 'matched'
                obj.verification_checked_at = now
                if not obj.verification_consent_at:
                    obj.verification_consent_at = now
                if not obj.registration_code:
                    obj.registration_code = _generate_registration_code()
                obj.save(update_fields=[
                    'verification_status', 'verification_result', 'verification_reason',
                    'verification_checked_at', 'verification_consent_at', 'registration_code', 'updated_at',
                ])
            recalc_donor(obj)
        log_activity(request.user, 'profile_updated', 'Donor profile updated', request)
        messages.success(request, tr('Profile updated successfully.'))
        if _handle_uploads(request, obj, cleaned):
            VerificationAttempt.objects.create(
                donor=obj,
                registration_code=obj.registration_code or '',
                outcome='UPLOAD_FAILED',
                reason_code='upload_failed',
                reason_message='Profile file upload failed.',
                ip_address=ip if ip != 'anon' else None,
            )
            return redirect('core:edit_profile')
        if ocr_res and ocr_res.matched:
            VerificationAttempt.objects.create(
                donor=obj,
                registration_code=obj.registration_code or '',
                outcome='MATCHED',
                reason_code='matched',
                reason_message='Details matched (profile update)',
                ip_address=ip if ip != 'anon' else None,
            )
        return redirect('core:donor_dashboard')
    return render(request, 'dashboard/edit_profile.html', {
        'form': form, 'donor': donor, 'adult_cutoff': eligibility.adult_cutoff(today()).isoformat(),
        'today': today().isoformat()})


@login_required
def notification_settings(request):
    donor = get_donor(request.user)
    if not donor:
        return redirect('core:register')
    form = NotificationSettingsForm(request.POST if request.method == 'POST' else None, instance=donor)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, tr('Notification settings saved.'))
        return redirect('core:notification_settings')
    return render(request, 'dashboard/notification_settings.html', {
        'form': form, 'donor': donor,
        'push_ready': push_configured(), 'vapid_public_key': settings.VAPID_PUBLIC_KEY,
        'subscriptions': request.user.push_subscriptions.filter(is_active=True).count(),
        'next_reminder': donor.reminders.filter(status='pending').first(),
    })


@login_required
@require_POST
def push_subscribe(request):
    try:
        body = json.loads(request.body.decode('utf-8'))
        endpoint = body['endpoint']
        keys = body['keys']
        p256dh, auth = keys['p256dh'], keys['auth']
    except (ValueError, KeyError, TypeError):
        return json_error('Invalid subscription')
    if not str(endpoint).startswith('https://') or len(endpoint) > 700:
        return json_error('Invalid endpoint')
    PushSubscription.objects.update_or_create(
        endpoint=endpoint,
        defaults=dict(
            user=request.user, p256dh=p256dh[:255], auth=auth[:255], is_active=True,
            failure_count=0, user_agent=request.META.get('HTTP_USER_AGENT', '')[:255],
        ),
    )
    return JsonResponse({'ok': True})


@login_required
@require_POST
def push_unsubscribe(request):
    try:
        endpoint = json.loads(request.body.decode('utf-8')).get('endpoint', '')
    except ValueError:
        return json_error('Invalid request')
    PushSubscription.objects.filter(user=request.user, endpoint=endpoint).delete()
    return JsonResponse({'ok': True})


def service_worker(request):
    resp = HttpResponse(render_to_string('sw.js'), content_type='application/javascript')
    resp['Service-Worker-Allowed'] = '/'
    resp['Cache-Control'] = 'no-cache'
    return resp


@login_required
def receiver_dashboard(request):
    """Receiver call history, recorded call outcomes, confirmation statuses, and hospital actions."""
    calls = (
        CallRecord.objects.filter(receiver=request.user)
        .select_related('donor_profile__user', 'confirmation_request', 'confirmation_request__hospital_location')
        .order_by('-created_at')[:100]
    )
    legacy_reqs = (
        DonorContactRequest.objects.filter(receiver=request.user, call_record__isnull=True)
        .select_related('donor_profile__user', 'hospital_location')
        .order_by('-created_at')[:50]
    )
    return render(request, 'dashboard/receiver.html', {
        'calls': calls,
        'requests': legacy_reqs,
        'outcome_choices': CallRecord.OUTCOME_CHOICES,
    })


@login_required
def notifications(request):
    notifs = Notification.objects.filter(user=request.user).order_by('-created_at')[:100]
    Notification.objects.filter(user=request.user, is_read=False).update(is_read=True)
    return render(request, 'notifications.html', {'notifications': notifs})


@login_required
@require_POST
def mark_notification_read(request, notif_id):
    Notification.objects.filter(id=notif_id, user=request.user).update(is_read=True)
    return JsonResponse({'success': True})


@login_required
@require_POST
def mark_all_read(request):
    Notification.objects.filter(user=request.user, is_read=False).update(is_read=True)
    return JsonResponse({'success': True})


# ─────────────────────────── STATIC PAGES ───────────────────────────
def about(request):
    return render(request, 'pages/about.html')


def contact(request):
    form = ContactForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, tr('Thank you for your message. We will get back to you soon.'))
        return redirect('core:contact')
    return render(request, 'pages/contact.html', {'form': form})


def privacy(request):
    return render(request, 'pages/privacy.html')


def terms(request):
    return render(request, 'pages/terms.html')


@login_required
@require_POST
def report_abuse(request, donor_id):
    donor = get_object_or_404(DonorProfile, id=donor_id)
    reason = request.POST.get('reason', '').strip()
    if reason:
        AbuseReport.objects.create(reporter=request.user, reported_donor=donor, reason=reason)
        log_activity(request.user, 'abuse_reported', f'donor={donor.id}', request)
        messages.success(request, tr('Report submitted. Our team will review it.'))
    return redirect('core:donor_directory')


# ─────────────────────────── STAFF DASHBOARD ───────────────────────────
_RE_LOG_12_DIGITS = re.compile(r'(?<!\d)\d{4}[\s\-]?\d{4}[\s\-]?\d{4}(?!\d)')
_RE_LOG_STORAGE_PATH = re.compile(r'(?:id-proofs|profile-photos)/[^\s,;\'"()<>]+')


def _sanitize_log_details(text):
    if not text:
        return '–'
    cleaned = _RE_LOG_12_DIGITS.sub('[REDACTED-ID]', text)
    cleaned = _RE_LOG_STORAGE_PATH.sub('[REDACTED-PATH]', cleaned)
    return cleaned


def _log_user_type(user):
    if not user:
        return 'Anonymous'
    if user.is_superuser or user.is_staff:
        return 'Admin'
    try:
        user.donor_profile
        return 'Donor'
    except DonorProfile.DoesNotExist:
        return 'Receiver'


def _log_result(action):
    low = (action or '').lower()
    if any(k in low for k in ('fail', 'reject', 'disabled')):
        return 'Failed'
    if any(k in low for k in ('lock', 'throttl', 'limit')):
        return 'Locked'
    return 'Success'


@admin_required
def admin_dashboard(request):
    refresh_due_donors()
    donors = DonorProfile.objects.select_related('user').all()
    q = request.GET.get('q', '').strip()
    bg_filter = request.GET.get('blood_group', '').strip()
    district_filter = request.GET.get('district', '').strip()
    status_filter = request.GET.get('status', '').strip()

    filtered = donors
    if q:
        filtered = filtered.filter(
            Q(mobile__icontains=q) | Q(user__first_name__icontains=q) | Q(user__last_name__icontains=q)
            | Q(locality__icontains=q)
        )
    if bg_filter:
        filtered = filtered.filter(blood_group=bg_filter)
    if district_filter:
        filtered = filtered.filter(district=district_filter)
    if status_filter == 'available':
        filtered = filtered.filter(is_available=True, is_active=True)
    elif status_filter == 'unavailable':
        filtered = filtered.filter(is_available=False, is_active=True)
    elif status_filter == 'disabled':
        filtered = filtered.filter(is_active=False)

    show_filtered = bool(q or bg_filter or district_filter or status_filter)
    found = filtered[:50] if show_filtered else donors[:20]

    blood_stats = (donors.values('blood_group').annotate(
        total=Count('id'), available=Count('id', filter=Q(is_available=True))).order_by('blood_group'))
    district_stats = (donors.values('district').annotate(
        total=Count('id'), available=Count('id', filter=Q(is_available=True))).order_by('district'))
    dup_groups = (donors.exclude(date_of_birth=None).values('user__first_name', 'user__last_name', 'date_of_birth')
                  .order_by().annotate(n=Count('id')).filter(n__gt=1))

    call_outcome_stats = (
        CallRecord.objects.exclude(outcome='')
        .values('outcome')
        .annotate(n=Count('id'))
        .order_by('-n')
    )
    since_24h = timezone.now() - timedelta(hours=24)
    high_volume_callers = (
        CallRecord.objects.filter(created_at__gte=since_24h)
        .values('receiver__username', 'receiver__first_name')
        .annotate(n=Count('id'))
        .filter(n__gte=10)
        .order_by('-n')
    )

    cfg = EligibilitySettings.load()
    return render(request, 'dashboard/admin_dashboard.html', {
        'total': donors.count(),
        'available': donors.filter(is_available=True, is_active=True).count(),
        'unavailable': donors.filter(is_available=False, is_active=True).count(),
        'disabled_count': donors.filter(is_active=False).count(),
        'missing_dob': donors.filter(date_of_birth__isnull=True).count(),
        'total_calls': CallRecord.objects.count(),
        'confirmed_requests': DonorContactRequest.objects.filter(
            status__in=('donor_confirmed', 'hospital_selected', 'location_sent')
        ).count(),
        'pending_requests_count': DonorContactRequest.objects.filter(
            status='receiver_confirmed', donor_responded=False
        ).count(),
        'blood_stats': blood_stats,
        'district_stats': district_stats,
        'call_outcome_stats': call_outcome_stats,
        'outcome_labels': dict(CallRecord.OUTCOME_CHOICES),
        'dup_groups': dup_groups,
        'found': found,
        'show_filtered': show_filtered,
        'q': q,
        'bg_filter': bg_filter,
        'district_filter': district_filter,
        'status_filter': status_filter,
        'blood_groups': [b for b, _ in BLOOD_GROUPS],
        'districts': KERALA_DISTRICTS,
        'cfg': cfg,
        'requests': DonorContactRequest.objects.select_related('receiver', 'donor_profile__user')[:15],
        'recent_calls': CallRecord.objects.select_related('receiver', 'donor_profile__user')[:15],
        'recent_donations': DonationRecord.objects.select_related('donor__user')[:15],
        'reminders': Reminder.objects.select_related('donor__user').order_by('-created_at')[:15],
        'abuse_reports': AbuseReport.objects.select_related('reporter', 'reported_donor__user').filter(is_reviewed=False)[:10],
        'high_volume_callers': high_volume_callers,
        'audit_logs': ActivityLog.objects.select_related('user')[:30],
        'reg_attempts_total': VerificationAttempt.objects.count(),
        'reg_matched_count': VerificationAttempt.objects.filter(outcome='MATCHED').count(),
        'reg_rejected_count': VerificationAttempt.objects.filter(outcome='REJECTED').count(),
        'reg_upload_failed_count': VerificationAttempt.objects.filter(outcome='UPLOAD_FAILED').count(),
        'reg_ocr_unavailable_count': VerificationAttempt.objects.filter(outcome='OCR_UNAVAILABLE').count(),
        'matched_donors_count': donors.filter(verification_status='MATCHED').count(),
        'legacy_donors_count': donors.filter(verification_status='NOT_CHECKED').count(),
        'recent_attempts': VerificationAttempt.objects.select_related('donor__user')[:20],
    })


@admin_required
@require_GET
def admin_activity_log(request):
    """Read-only paginated (50/page) ActivityLog with date/action filters and secret redaction."""
    logs = ActivityLog.objects.select_related('user', 'user__donor_profile').order_by('-created_at', '-id')
    from_date = request.GET.get('from_date', '').strip()
    to_date = request.GET.get('to_date', '').strip()
    action_filter = request.GET.get('action', '').strip()

    if from_date:
        try:
            logs = logs.filter(created_at__date__gte=date.fromisoformat(from_date))
        except ValueError:
            from_date = ''
    if to_date:
        try:
            logs = logs.filter(created_at__date__lte=date.fromisoformat(to_date))
        except ValueError:
            to_date = ''
    if action_filter:
        logs = logs.filter(action=action_filter)

    action_choices = list(
        ActivityLog.objects.order_by('action').values_list('action', flat=True).distinct()
    )
    paginator = Paginator(logs, 50)
    page_obj = paginator.get_page(request.GET.get('page'))
    rows = [
        {
            'created_at': item.created_at,
            'user_type': _log_user_type(item.user),
            'user_display': item.user.username if item.user else '–',
            'action': item.action,
            'result': _log_result(item.action),
            'details': _sanitize_log_details(item.description),
        }
        for item in page_obj.object_list
    ]
    params = request.GET.copy()
    params.pop('page', None)
    return render(request, 'dashboard/admin_activity_log.html', {
        'page_obj': page_obj,
        'rows': rows,
        'from_date': from_date,
        'to_date': to_date,
        'action_filter': action_filter,
        'action_choices': action_choices,
        'querystring': params.urlencode(),
    })


@admin_required
@require_POST
def admin_donor_action(request, donor_id):
    """Enable/disable donor account or toggle eligibility hold with audit logging."""
    donor = get_object_or_404(DonorProfile.objects.select_related('user'), id=donor_id)
    action = request.POST.get('action')
    if action == 'disable':
        donor.is_active = False
        donor.is_available = False
        donor.save(update_fields=['is_active', 'is_available', 'updated_at'])
        donor.user.is_active = False
        donor.user.save(update_fields=['is_active'])
        log_activity(request.user, 'admin_disable_donor', f'donor={donor.id} ({donor.mobile})', request)
        messages.warning(request, tr('Donor account has been disabled.'))
    elif action == 'reactivate':
        donor.is_active = True
        donor.save(update_fields=['is_active', 'updated_at'])
        donor.user.is_active = True
        donor.user.save(update_fields=['is_active'])
        recalc_donor(donor)
        log_activity(request.user, 'admin_reactivate_donor', f'donor={donor.id} ({donor.mobile})', request)
        messages.success(request, tr('Donor account has been reactivated.'))
    elif action == 'hold':
        donor.eligibility_hold = True
        donor.save(update_fields=['eligibility_hold', 'updated_at'])
        recalc_donor(donor)
        log_activity(request.user, 'admin_hold_donor', f'donor={donor.id}', request)
        messages.info(request, tr('Eligibility hold applied to donor profile.'))
    elif action == 'unhold':
        donor.eligibility_hold = False
        donor.save(update_fields=['eligibility_hold', 'updated_at'])
        recalc_donor(donor)
        log_activity(request.user, 'admin_unhold_donor', f'donor={donor.id}', request)
        messages.success(request, tr('Eligibility hold removed from donor profile.'))
    return redirect('core:admin_dashboard')


# ─────────────────────────── ERROR HANDLERS ───────────────────────────
def custom_404(request, exception):
    return render(request, 'errors/404.html', status=404)


def custom_500(request):
    return render(request, 'errors/500.html', status=500)
