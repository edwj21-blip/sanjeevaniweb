"""Forms for Sanjeevani."""
from django import forms
from django.conf import settings
from django.contrib.auth.models import User
from django.core.validators import RegexValidator

from . import eligibility
from .models import (
    DONATION_TYPES, BLOOD_GROUPS, KERALA_DISTRICTS, ContactMessage, DonorProfile,
)
from .services import DonationError, today, validate_donation_date
from .storage import get_storage
from .translations import tr
from .uploads import (
    ID_ACCEPT_ATTR, PHOTO_ACCEPT_ATTR, validate_id_proof, validate_profile_photo,
)

phone_validator = RegexValidator(regex=r'^[6-9]\d{9}$', message='Enter a valid 10-digit Indian mobile number.')

UNDER_18_MESSAGE = "You must be at least 18 years old to register as a blood donor."

FC = {'class': 'form-control'}
FS = {'class': 'form-select'}
FCHK = {'class': 'form-check-input'}


def _tr_choices(choices):
    return [(v, tr(l)) for v, l in choices]


def _photo_widget(field_id):
    return forms.FileInput(attrs={
        **FC, 'id': field_id, 'accept': PHOTO_ACCEPT_ATTR, 'data-upload': 'photo',
        'data-exts': 'jpg,jpeg,png,webp', 'data-max-bytes': str(settings.PROFILE_PHOTO_MAX_BYTES),
    })


def _id_widget(field_id):
    return forms.FileInput(attrs={
        **FC, 'id': field_id, 'accept': ID_ACCEPT_ATTR, 'data-upload': 'id',
        'data-exts': 'pdf,jpg,jpeg,png', 'data-max-bytes': str(settings.ID_PROOF_MAX_BYTES),
    })


class UploadCleaningMixin:
    """Server-side validation for the optional photo / ID fields (never trusts the browser)."""

    def _clean_upload(self, name, validator):
        f = self.cleaned_data.get(name)
        if not f:
            return None
        clean = validator(f)                       # raises ValidationError
        if get_storage() is None:
            raise forms.ValidationError(tr('File uploads are temporarily unavailable. Please try again later.'))
        return clean

    def clean_profile_photo(self):
        return self._clean_upload('profile_photo', validate_profile_photo)

    def clean_id_proof(self):
        return self._clean_upload('id_proof', validate_id_proof)


class DonorRegistrationForm(UploadCleaningMixin, forms.Form):
    full_name = forms.CharField(max_length=100, widget=forms.TextInput(attrs=FC))
    mobile = forms.CharField(max_length=10, widget=forms.TextInput(attrs={**FC, 'inputmode': 'numeric'}))
    email = forms.EmailField(required=False, widget=forms.EmailInput(attrs=FC))
    password = forms.CharField(min_length=6, widget=forms.PasswordInput(attrs=FC))
    confirm_password = forms.CharField(widget=forms.PasswordInput(attrs=FC))
    date_of_birth = forms.DateField(input_formats=['%Y-%m-%d'], widget=forms.DateInput(attrs={**FC, 'type': 'date', 'id': 'id_date_of_birth'}, format='%Y-%m-%d'))
    blood_group = forms.ChoiceField(choices=[('', '--')] + BLOOD_GROUPS, widget=forms.Select(attrs=FS))
    district = forms.ChoiceField(choices=[('', '--')] + list(KERALA_DISTRICTS), widget=forms.Select(attrs=FS))
    locality = forms.CharField(max_length=100, widget=forms.TextInput(attrs=FC))
    address = forms.CharField(max_length=300, required=False, widget=forms.Textarea(attrs={**FC, 'rows': 2}))
    donation_history_choice = forms.ChoiceField(
        choices=DonorProfile.DONATION_HISTORY_CHOICES,
        initial='first_time',
        widget=forms.RadioSelect(attrs={'class': 'form-check-input'}),
    )
    last_donation_date = forms.DateField(input_formats=['%Y-%m-%d'], required=False, widget=forms.DateInput(attrs={**FC, 'type': 'date'}, format='%Y-%m-%d'))
    last_donation_type = forms.ChoiceField(required=False, choices=DONATION_TYPES, initial='whole_blood',
                                           widget=forms.Select(attrs=FS))
    share_contact = forms.BooleanField(required=False, widget=forms.CheckboxInput(attrs=FCHK))  # consent to be contacted (validated below)
    health_declaration = forms.BooleanField(required=False, widget=forms.CheckboxInput(attrs=FCHK))
    show_in_directory = forms.BooleanField(required=False, initial=True, widget=forms.CheckboxInput(attrs=FCHK))
    show_last_donation_date = forms.BooleanField(required=False, widget=forms.CheckboxInput(attrs=FCHK))
    # Mandatory uploads & OCR consent on registration (stored privately; see core.storage)
    profile_photo = forms.FileField(
        required=True,
        error_messages={'required': tr('Please upload a profile photograph.')},
        widget=_photo_widget('id_profile_photo'),
    )
    id_proof = forms.FileField(
        required=True,
        error_messages={'required': tr('Please upload an ID document (masked Aadhaar, Voter ID, Driving Licence, or Passport).')},
        widget=_id_widget('id_id_proof'),
    )
    ocr_consent = forms.BooleanField(required=False, widget=forms.CheckboxInput(attrs=FCHK))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['last_donation_type'].choices = _tr_choices(DONATION_TYPES)
        self.fields['donation_history_choice'].choices = _tr_choices(DonorProfile.DONATION_HISTORY_CHOICES)
        self.fields['district'].choices = [('', '--')] + _tr_choices(KERALA_DISTRICTS)

    def clean_mobile(self):
        mobile = self.cleaned_data['mobile'].strip()
        phone_validator(mobile)
        if DonorProfile.objects.filter(mobile=mobile).exists() or User.objects.filter(username=mobile).exists():
            raise forms.ValidationError(tr('This mobile number is already registered.'))
        return mobile

    def clean_date_of_birth(self):
        dob = self.cleaned_data['date_of_birth']
        if dob > today():
            raise forms.ValidationError(tr('Date of birth cannot be in the future.'))
        if not eligibility.is_adult(dob, today()):
            raise forms.ValidationError(tr(UNDER_18_MESSAGE))
        return dob

    def clean_share_contact(self):
        if not self.cleaned_data.get('share_contact'):
            raise forms.ValidationError(tr('You must agree to be contacted to register as a donor.'))
        return True

    def clean_health_declaration(self):
        # Availability is automatic: a first-time donor becomes Available as soon as they
        # have made this declaration, so it is required at registration.
        if not self.cleaned_data.get('health_declaration'):
            raise forms.ValidationError(tr('Please confirm the health declaration to register as a donor.'))
        return True

    def clean_ocr_consent(self):
        if not self.cleaned_data.get('ocr_consent'):
            raise forms.ValidationError(
                tr('Please give your consent for reading your name and date of birth from your ID document.')
            )
        return True

    def clean_profile_photo(self):
        cleaned = super().clean_profile_photo()
        if not cleaned:
            raise forms.ValidationError(tr('Please upload a profile photograph.'))
        return cleaned

    def clean_id_proof(self):
        cleaned = super().clean_id_proof()
        if not cleaned:
            raise forms.ValidationError(tr('Please upload an ID document (masked Aadhaar, Voter ID, Driving Licence, or Passport).'))
        return cleaned

    def clean(self):
        cleaned = super().clean()
        if cleaned.get('password') and cleaned.get('confirm_password') \
                and cleaned['password'] != cleaned['confirm_password']:
            self.add_error('confirm_password', tr('Passwords do not match.'))
        history_choice = cleaned.get('donation_history_choice', 'first_time')
        last = cleaned.get('last_donation_date')
        dob = cleaned.get('date_of_birth')
        if history_choice == 'first_time':
            cleaned['last_donation_date'] = None
        else:
            if not last:
                self.add_error('last_donation_date', tr('Please enter your last blood donation date.'))
            elif last > today():
                self.add_error('last_donation_date', tr('Donation date cannot be in the future.'))
            elif dob and last < eligibility.eighteenth_birthday(dob):
                self.add_error('last_donation_date', tr('Donation date cannot be before you turned 18.'))
        return cleaned


class ReceiverSignupForm(forms.Form):
    full_name = forms.CharField(max_length=100, widget=forms.TextInput(attrs=FC))
    mobile = forms.CharField(max_length=10, validators=[phone_validator], widget=forms.TextInput(attrs=FC))
    password = forms.CharField(min_length=6, widget=forms.PasswordInput(attrs=FC))
    confirm_password = forms.CharField(widget=forms.PasswordInput(attrs=FC))

    def clean_mobile(self):
        mobile = self.cleaned_data['mobile'].strip()
        if User.objects.filter(username=mobile).exists():
            raise forms.ValidationError(tr('This mobile number is already registered.'))
        return mobile

    def clean(self):
        cleaned = super().clean()
        if cleaned.get('password') and cleaned.get('confirm_password') \
                and cleaned['password'] != cleaned['confirm_password']:
            self.add_error('confirm_password', tr('Passwords do not match.'))
        return cleaned


class DonorProfileEditForm(UploadCleaningMixin, forms.ModelForm):
    """Availability, last donation date and eligibility are deliberately NOT editable here."""
    full_name = forms.CharField(max_length=100, widget=forms.TextInput(attrs=FC))
    profile_photo = forms.FileField(required=False, widget=_photo_widget('id_profile_photo'))
    id_proof = forms.FileField(required=False, widget=_id_widget('id_id_proof'))
    remove_profile_photo = forms.BooleanField(required=False, widget=forms.CheckboxInput(attrs=FCHK))
    remove_id_proof = forms.BooleanField(required=False, widget=forms.CheckboxInput(attrs=FCHK))

    class Meta:
        model = DonorProfile
        fields = ['date_of_birth', 'blood_group', 'district', 'locality', 'address',
                  'health_declaration', 'show_in_directory', 'share_contact', 'show_last_donation_date']
        widgets = {
            'date_of_birth': forms.DateInput(attrs={**FC, 'type': 'date', 'id': 'id_date_of_birth'}, format='%Y-%m-%d'),
            'blood_group': forms.Select(attrs=FS),
            'district': forms.Select(attrs=FS),
            'locality': forms.TextInput(attrs=FC),
            'address': forms.Textarea(attrs={**FC, 'rows': 2}),
            'health_declaration': forms.CheckboxInput(attrs=FCHK),
            'show_in_directory': forms.CheckboxInput(attrs=FCHK),
            'share_contact': forms.CheckboxInput(attrs=FCHK),
            'show_last_donation_date': forms.CheckboxInput(attrs=FCHK),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['date_of_birth'].required = True
        self.fields['district'].choices = _tr_choices(KERALA_DISTRICTS)
        if self.instance and self.instance.pk:
            self.fields['full_name'].initial = self.instance.user.get_full_name()

    def clean_date_of_birth(self):
        dob = self.cleaned_data['date_of_birth']
        if dob > today():
            raise forms.ValidationError(tr('Date of birth cannot be in the future.'))
        if not eligibility.is_adult(dob, today()):
            raise forms.ValidationError(tr(UNDER_18_MESSAGE))
        return dob


class DonationUpdateForm(forms.Form):
    donation_date = forms.DateField(input_formats=['%Y-%m-%d'], widget=forms.DateInput(attrs={**FC, 'type': 'date'}, format='%Y-%m-%d'))
    donation_type = forms.ChoiceField(choices=DONATION_TYPES, initial='whole_blood', widget=forms.Select(attrs=FS))

    def __init__(self, *args, donor=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.donor = donor
        self.fields['donation_type'].choices = _tr_choices(DONATION_TYPES)

    def clean(self):
        cleaned = super().clean()
        d, kind = cleaned.get('donation_date'), cleaned.get('donation_type')
        if d and kind:
            try:
                validate_donation_date(self.donor, d, kind)
            except DonationError as exc:
                msgs = {
                    'future': 'Donation date cannot be in the future.',
                    'before_18': 'Donation date cannot be before you turned 18.',
                    'duplicate': 'A donation is already recorded for this date.',
                    'too_close': 'This date is too close to another recorded donation.',
                }
                self.add_error('donation_date', tr(msgs.get(str(exc), 'Invalid donation date.')))
        return cleaned


class NotificationSettingsForm(forms.ModelForm):
    class Meta:
        model = DonorProfile
        fields = ['notify_reminders']
        widgets = {'notify_reminders': forms.CheckboxInput(attrs=FCHK)}


class MobileLoginForm(forms.Form):
    mobile = forms.CharField(max_length=10, widget=forms.TextInput(attrs={**FC, 'inputmode': 'numeric'}))
    password = forms.CharField(widget=forms.PasswordInput(attrs=FC))


class AdminLoginForm(forms.Form):
    username = forms.CharField(
        max_length=150,
        widget=forms.TextInput(attrs={**FC, 'autocomplete': 'username'}),
    )
    password = forms.CharField(
        widget=forms.PasswordInput(attrs={**FC, 'autocomplete': 'current-password'}),
    )


class ContactForm(forms.ModelForm):
    class Meta:
        model = ContactMessage
        fields = ['name', 'email', 'mobile', 'subject', 'message']
        widgets = {
            'name': forms.TextInput(attrs=FC), 'email': forms.EmailInput(attrs=FC),
            'mobile': forms.TextInput(attrs=FC), 'subject': forms.TextInput(attrs=FC),
            'message': forms.Textarea(attrs={**FC, 'rows': 5}),
        }


class DonorSearchForm(forms.Form):
    AVAIL = [('', 'All'), ('available', 'Available'), ('unavailable', 'Unavailable')]
    blood_group = forms.ChoiceField(choices=[('', '--')] + BLOOD_GROUPS, required=False, widget=forms.Select(attrs=FS))
    district = forms.ChoiceField(choices=[('', '--')] + list(KERALA_DISTRICTS), required=False, widget=forms.Select(attrs=FS))
    locality = forms.CharField(required=False, widget=forms.TextInput(attrs=FC))
    name = forms.CharField(required=False, widget=forms.TextInput(attrs=FC))
    availability = forms.ChoiceField(choices=AVAIL, required=False, widget=forms.Select(attrs=FS))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['availability'].choices = _tr_choices(self.AVAIL)
        self.fields['district'].choices = [('', '--')] + _tr_choices(KERALA_DISTRICTS)
