"""
Core models for Sanjeevani Blood Donor Connection Platform.
"""
from django.db import models
from django.contrib.auth.models import User
from django.utils import timezone
from django.core.validators import RegexValidator
from datetime import date

from . import eligibility

# Kerala Districts
KERALA_DISTRICTS = [
    ('thiruvananthapuram', 'Thiruvananthapuram'),
    ('kollam', 'Kollam'),
    ('pathanamthitta', 'Pathanamthitta'),
    ('alappuzha', 'Alappuzha'),
    ('kottayam', 'Kottayam'),
    ('idukki', 'Idukki'),
    ('ernakulam', 'Ernakulam'),
    ('thrissur', 'Thrissur'),
    ('palakkad', 'Palakkad'),
    ('malappuram', 'Malappuram'),
    ('kozhikode', 'Kozhikode'),
    ('wayanad', 'Wayanad'),
    ('kannur', 'Kannur'),
    ('kasaragod', 'Kasaragod'),
]

BLOOD_GROUPS = [
    ('A+', 'A+'),
    ('A-', 'A-'),
    ('B+', 'B+'),
    ('B-', 'B-'),
    ('AB+', 'AB+'),
    ('AB-', 'AB-'),
    ('O+', 'O+'),
    ('O-', 'O-'),
]

phone_validator = RegexValidator(
    regex=r'^[6-9]\d{9}$',
    message='Enter a valid 10-digit Indian mobile number.'
)


class DonorQuerySet(models.QuerySet):
    def searchable(self):
        """Donors shown publicly: active, opted-in, 18+, and either matched or legacy not-checked."""
        return self.filter(
            is_active=True, show_in_directory=True,
            date_of_birth__isnull=False,
            date_of_birth__lte=eligibility.adult_cutoff(),
            verification_status__in=('MATCHED', 'NOT_CHECKED'),
        )


class DonorProfile(models.Model):
    """Extended profile for blood donors."""
    DONATION_HISTORY_CHOICES = [
        ('first_time', 'First-time donor'),
        ('previously_donated', 'Previously donated'),
    ]
    VERIFICATION_STATUS_CHOICES = [
        ('NOT_CHECKED', 'Not checked'),
        ('MATCHED', 'Details matched'),
        ('REJECTED', 'Rejected'),
        ('OCR_UNAVAILABLE', 'OCR unavailable'),
    ]

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='donor_profile')
    mobile = models.CharField(max_length=10, unique=True, validators=[phone_validator])
    blood_group = models.CharField(max_length=5, choices=BLOOD_GROUPS, db_index=True)
    district = models.CharField(max_length=50, choices=KERALA_DISTRICTS, db_index=True)
    locality = models.CharField(max_length=100)
    address = models.TextField(blank=True)
    date_of_birth = models.DateField(null=True, blank=True)
    donation_history_choice = models.CharField(
        max_length=20, choices=DONATION_HISTORY_CHOICES, default='first_time'
    )
    last_donation_date = models.DateField(null=True, blank=True)
    next_eligible_date = models.DateField(null=True, blank=True)
    # LEGACY: donors can no longer set availability by hand. The column is kept so no data is
    # lost and old migrations stay valid; it is ignored by the eligibility calculation.
    voluntary_available = models.BooleanField(default=False)
    # is_available is derived automatically (see core.services.recalc_donor)
    is_available = models.BooleanField(default=False, db_index=True)
    eligibility_hold = models.BooleanField(default=False)
    hold_reason = models.CharField(max_length=200, blank=True)
    health_declaration = models.BooleanField(default=False)
    notify_reminders = models.BooleanField(default=True)
    show_in_directory = models.BooleanField(default=True)
    share_contact = models.BooleanField(default=True)
    show_last_donation_date = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True, db_index=True)
    # Private uploads. Only the storage PATH is kept here; the files live in the private
    # Supabase Storage bucket and are never exposed publicly (see core.views / core.storage).
    profile_photo_path = models.CharField(max_length=255, blank=True, default='')
    id_proof_path = models.CharField(max_length=255, blank=True, default='')
    id_proof_content_type = models.CharField(max_length=50, blank=True, default='')
    id_proof_uploaded_at = models.DateTimeField(null=True, blank=True)
    # Automated local OCR check (NOT government verification). Existing rows keep NOT_CHECKED.
    registration_code = models.CharField(max_length=24, unique=True, null=True, blank=True, db_index=True)
    verification_status = models.CharField(
        max_length=20, choices=VERIFICATION_STATUS_CHOICES, default='NOT_CHECKED', db_index=True
    )
    verification_result = models.CharField(max_length=120, blank=True, default='')
    verification_reason = models.CharField(max_length=255, blank=True, default='')
    verification_checked_at = models.DateTimeField(null=True, blank=True)
    verification_consent_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = DonorQuerySet.as_manager()

    def __str__(self):
        return f"{self.user.get_full_name()} - {self.blood_group} ({self.district})"

    @property
    def age(self):
        return eligibility.calculate_age(self.date_of_birth) if self.date_of_birth else None

    @property
    def is_verified_adult(self):
        return eligibility.is_adult(self.date_of_birth)

    def get_display_name(self):
        return self.user.get_full_name() or self.user.username

    @property
    def has_profile_photo(self):
        return bool(self.profile_photo_path)

    @property
    def has_id_proof(self):
        return bool(self.id_proof_path)

    def get_whatsapp_number(self):
        """Return number formatted for WhatsApp (91 + mobile)."""
        return f"91{self.mobile}"

    def can_donate(self):
        """Current availability as calculated by the eligibility rules."""
        return self.is_available

    @property
    def is_directory_verified(self):
        return self.verification_status in ('MATCHED', 'NOT_CHECKED')

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Donor Profile'
        verbose_name_plural = 'Donor Profiles'
        indexes = [
            models.Index(fields=['is_active', 'show_in_directory', 'blood_group', 'district'], name='idx_donor_search'),
        ]


class CallRecord(models.Model):
    """Records every Call Now attempt and the receiver's recorded call outcome."""
    OUTCOME_CHOICES = [
        ('verbally_agreed', 'Donor verbally agreed'),
        ('declined', 'Donor declined'),
        ('no_answer', 'No answer'),
        ('call_later', 'Call Later'),
        ('not_connected', 'Call Not Connected'),
    ]
    STATUS_CHOICES = [
        ('initiated', 'Call Initiated'),
        ('recorded', 'Outcome Recorded'),
        ('expired', 'Expired'),
    ]

    receiver = models.ForeignKey(User, on_delete=models.CASCADE, related_name='call_records_made')
    donor_profile = models.ForeignKey(DonorProfile, on_delete=models.CASCADE, related_name='call_records_received')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='initiated', db_index=True)
    outcome = models.CharField(max_length=30, choices=OUTCOME_CHOICES, blank=True, db_index=True)
    outcome_at = models.DateTimeField(null=True, blank=True)
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.receiver.username} → {self.donor_profile} [{self.outcome or self.status}]"

    @property
    def can_retry(self):
        return self.outcome in ('call_later', 'not_connected')

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Call Record'
        verbose_name_plural = 'Call Records'


class DonorContactRequest(models.Model):
    """Confirmation request created ONLY when the receiver records 'Donor verbally agreed'."""
    STATUS_CHOICES = [
        ('initiated', 'Call Initiated'),
        ('not_connected', 'Receiver Not Connected'),
        ('receiver_confirmed', 'Pending Donor Confirmation'),
        ('donor_confirmed', 'Donor Confirmed'),
        ('donor_declined', 'Unavailable'),
        ('hospital_selected', 'Hospital Selected'),
        ('whatsapp_sent', 'WhatsApp Confirmation Sent (legacy)'),
        ('location_sent', 'Hospital Location Sent'),
        ('expired', 'Expired'),
    ]

    call_record = models.OneToOneField(
        CallRecord, on_delete=models.SET_NULL, null=True, blank=True, related_name='confirmation_request'
    )
    receiver = models.ForeignKey(User, on_delete=models.CASCADE, related_name='contact_requests_made')
    donor_profile = models.ForeignKey(DonorProfile, on_delete=models.CASCADE, related_name='contact_requests_received')
    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default='initiated', db_index=True)
    receiver_confirmed_call = models.BooleanField(default=False)
    receiver_confirmed_at = models.DateTimeField(null=True, blank=True)
    donor_responded = models.BooleanField(default=False)
    donor_response_at = models.DateTimeField(null=True, blank=True)
    whatsapp_opened = models.BooleanField(default=False)
    whatsapp_opened_at = models.DateTimeField(null=True, blank=True)
    location_whatsapp_opened = models.BooleanField(default=False)
    location_whatsapp_opened_at = models.DateTimeField(null=True, blank=True)
    receiver_ack = models.BooleanField(default=False)
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.receiver.username} → {self.donor_profile} [{self.status}]"

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Donor Contact Request'
        verbose_name_plural = 'Donor Contact Requests'


class HospitalLocationDetails(models.Model):
    """Hospital location shared by receiver to donor."""
    contact_request = models.OneToOneField(
        DonorContactRequest, on_delete=models.CASCADE, related_name='hospital_location'
    )
    hospital_name = models.CharField(max_length=200)
    district = models.CharField(max_length=50, choices=KERALA_DISTRICTS, blank=True)
    full_address = models.TextField()
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    place_id = models.CharField(max_length=300, blank=True)
    google_maps_link = models.URLField(max_length=500)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.hospital_name} - {self.contact_request}"

    class Meta:
        verbose_name = 'Hospital Location'
        verbose_name_plural = 'Hospital Locations'


class Notification(models.Model):
    """In-app notifications for donors and receivers."""
    NOTIF_TYPES = [
        ('call_initiated', 'Call Initiated'),
        ('call_confirmed', 'Call Confirmed'),
        ('donor_confirmed', 'Donor Confirmed'),
        ('donor_declined', 'Donor Declined'),
        ('whatsapp_sent', 'WhatsApp Sent'),
        ('location_shared', 'Location Shared'),
        ('donor_request', 'Donor Request'),
        ('reminder', 'Donation Reminder'),
        ('general', 'General'),
    ]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='notifications')
    contact_request = models.ForeignKey(
        DonorContactRequest, on_delete=models.CASCADE, null=True, blank=True, related_name='notifications'
    )
    notification_type = models.CharField(max_length=30, choices=NOTIF_TYPES, default='general')
    title = models.CharField(max_length=200)
    message = models.TextField()
    is_read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.user.username}: {self.title}"

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Notification'
        verbose_name_plural = 'Notifications'


class ContactMessage(models.Model):
    """Contact form submissions."""
    name = models.CharField(max_length=100)
    email = models.EmailField()
    mobile = models.CharField(max_length=10, blank=True)
    subject = models.CharField(max_length=200)
    message = models.TextField()
    is_resolved = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.name} - {self.subject}"

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Contact Message'
        verbose_name_plural = 'Contact Messages'


class AbuseReport(models.Model):
    """Reports of inappropriate donor profiles."""
    reporter = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    reported_donor = models.ForeignKey(DonorProfile, on_delete=models.CASCADE, related_name='abuse_reports')
    reason = models.TextField()
    is_reviewed = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Report on {self.reported_donor} by {self.reporter}"

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Abuse Report'
        verbose_name_plural = 'Abuse Reports'


class ActivityLog(models.Model):
    """System activity log for admin monitoring."""
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    action = models.CharField(max_length=100)
    description = models.TextField(blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.user} - {self.action} at {self.created_at}"

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Activity Log'
        verbose_name_plural = 'Activity Logs'


DONATION_TYPES = [
    ('whole_blood', 'Whole blood'),
    ('platelets', 'Platelets'),
    ('plasma', 'Plasma'),
]


class EligibilitySettings(models.Model):
    """Single-row, admin-editable eligibility policy (no hardcoded medical period)."""
    NO_HISTORY_CHOICES = [
        ('available', 'Available if the donor has made the health declaration'),
        ('unavailable', 'Unavailable until a donation date is recorded'),
    ]
    whole_blood_interval_days = models.PositiveIntegerField(default=90)
    whole_blood_interval_months = models.PositiveIntegerField(default=3)
    use_calendar_months = models.BooleanField(default=True)
    platelet_interval_days = models.PositiveIntegerField(default=90)
    plasma_interval_days = models.PositiveIntegerField(default=90)
    no_history_policy = models.CharField(max_length=20, choices=NO_HISTORY_CHOICES, default='available')
    reminder_days_before = models.PositiveIntegerField(default=7)
    interval_validated_by = models.CharField(max_length=200, blank=True)
    interval_validated_on = models.DateField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Eligibility Settings'
        verbose_name_plural = 'Eligibility Settings'

    def __str__(self):
        return 'Eligibility settings'

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    def interval_for(self, donation_type):
        return {
            'platelets': self.platelet_interval_days,
            'plasma': self.plasma_interval_days,
        }.get(donation_type, self.whole_blood_interval_days)

    def months_for(self, donation_type):
        if donation_type == 'whole_blood' and self.use_calendar_months:
            return self.whole_blood_interval_months
        return None

    @property
    def is_validated(self):
        return bool(self.interval_validated_by and self.interval_validated_on)


class LoginThrottle(models.Model):
    """Tracks failed login attempts for brute-force protection across workers."""
    identifier = models.CharField(max_length=150, db_index=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    failed_attempts = models.PositiveIntegerField(default=0)
    locked_until = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['identifier', 'ip_address'], name='uniq_login_throttle'),
        ]
        verbose_name = 'Login Throttle'
        verbose_name_plural = 'Login Throttles'

    def __str__(self):
        return f"{self.identifier} ({self.ip_address}) - {self.failed_attempts}"


class DonationRecord(models.Model):
    """One completed (or cancelled/corrected) donation in a donor's history."""
    STATUS_CHOICES = [('completed', 'Completed'), ('cancelled', 'Cancelled (admin correction)')]
    SOURCE_CHOICES = [
        ('self', 'Donor'), ('registration', 'Registration'),
        ('admin', 'Administrator'), ('migration', 'Imported from earlier data'),
    ]
    donor = models.ForeignKey(DonorProfile, on_delete=models.CASCADE, related_name='donations')
    donation_date = models.DateField()
    donation_type = models.CharField(max_length=20, choices=DONATION_TYPES, default='whole_blood')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='completed')
    next_eligible_date = models.DateField(null=True, blank=True)
    source = models.CharField(max_length=20, choices=SOURCE_CHOICES, default='self')
    note = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-donation_date', '-id']
        verbose_name = 'Donation Record'
        verbose_name_plural = 'Donation Records'
        constraints = [
            models.UniqueConstraint(
                fields=['donor', 'donation_date'],
                condition=models.Q(status='completed'),
                name='uniq_completed_donation_per_day',
            ),
        ]

    def __str__(self):
        return f"{self.donor} - {self.donation_date} ({self.status})"


class Reminder(models.Model):
    """Server-side scheduled 'next eligible date is approaching' reminder."""
    STATUS_CHOICES = [
        ('pending', 'Pending'), ('processing', 'Processing'), ('sent', 'Sent'),
        ('cancelled', 'Cancelled / replaced'), ('skipped', 'Skipped (notifications off)'),
    ]
    donor = models.ForeignKey(DonorProfile, on_delete=models.CASCADE, related_name='reminders')
    target_date = models.DateField()
    remind_on = models.DateField()
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    push_status = models.CharField(max_length=100, blank=True)
    notification = models.ForeignKey(
        Notification, on_delete=models.SET_NULL, null=True, blank=True, related_name='reminders'
    )
    sent_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['remind_on']
        verbose_name = 'Reminder'
        verbose_name_plural = 'Reminders'
        constraints = [
            models.UniqueConstraint(fields=['donor', 'target_date'], name='uniq_reminder_per_target'),
        ]

    def __str__(self):
        return f"Reminder for {self.donor} on {self.remind_on} [{self.status}]"


class PushSubscription(models.Model):
    """Browser Web Push subscription (VAPID)."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='push_subscriptions')
    endpoint = models.CharField(max_length=700, unique=True)
    p256dh = models.CharField(max_length=255)
    auth = models.CharField(max_length=255)
    user_agent = models.CharField(max_length=255, blank=True)
    is_active = models.BooleanField(default=True)
    failure_count = models.PositiveIntegerField(default=0)
    last_error = models.TextField(blank=True)
    last_success_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Push Subscription'
        verbose_name_plural = 'Push Subscriptions'

    def __str__(self):
        return f"{self.user.username} push ({'active' if self.is_active else 'inactive'})"


class DeviceToken(models.Model):
    """SHA-256 hashed same-device recognition token stored in an HttpOnly cookie."""
    donor = models.ForeignKey(DonorProfile, on_delete=models.CASCADE, related_name='device_tokens')
    token_hash = models.CharField(max_length=64, unique=True, db_index=True)
    device_label = models.CharField(max_length=120, blank=True, default='')
    is_revoked = models.BooleanField(default=False, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Device Recognition Token'
        verbose_name_plural = 'Device Recognition Tokens'

    def __str__(self):
        state = 'revoked' if self.is_revoked else 'active'
        return f"DeviceToken({self.donor_id}, {state})"


class VerificationAttempt(models.Model):
    """Audit metrics for registration & local OCR document matching (no ID numbers stored)."""
    OUTCOME_CHOICES = [
        ('MATCHED', 'Details matched'),
        ('REJECTED', 'Rejected'),
        ('UPLOAD_FAILED', 'Upload failed'),
        ('OCR_UNAVAILABLE', 'OCR unavailable'),
    ]
    donor = models.ForeignKey(
        DonorProfile, on_delete=models.SET_NULL, null=True, blank=True, related_name='verification_attempts'
    )
    registration_code = models.CharField(max_length=24, blank=True, default='')
    outcome = models.CharField(max_length=20, choices=OUTCOME_CHOICES, db_index=True)
    reason_code = models.CharField(max_length=50, blank=True, default='')
    reason_message = models.CharField(max_length=255, blank=True, default='')
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Registration Verification Attempt'
        verbose_name_plural = 'Registration Verification Attempts'

    def __str__(self):
        return f"{self.outcome} ({self.reason_code or '-'}) @ {self.created_at:%Y-%m-%d %H:%M}"
