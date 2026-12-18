
"""
Django settings for Sanjeevani project.
"""

import os
from pathlib import Path

from decouple import config
import dj_database_url


BASE_DIR = Path(__file__).resolve().parent.parent


# Security settings
SECRET_KEY = config(
    'SECRET_KEY',
    default='django-insecure-sanjeevani-change-in-production-2024'
)

DEBUG = config('DEBUG', default=True, cast=bool)

ALLOWED_HOSTS = [
    h.strip()
    for h in config(
        'ALLOWED_HOSTS',
        default='localhost,127.0.0.1,testserver'
    ).split(',')
    if h.strip()
]

CSRF_TRUSTED_ORIGINS = [
    o.strip()
    for o in config('CSRF_TRUSTED_ORIGINS', default='').split(',')
    if o.strip()
]


# Render hostname configuration
RENDER_EXTERNAL_HOSTNAME = config(
    'RENDER_EXTERNAL_HOSTNAME',
    default=''
)

if RENDER_EXTERNAL_HOSTNAME:
    if RENDER_EXTERNAL_HOSTNAME not in ALLOWED_HOSTS:
        ALLOWED_HOSTS.append(RENDER_EXTERNAL_HOSTNAME)

    origin = f'https://{RENDER_EXTERNAL_HOSTNAME}'

    if origin not in CSRF_TRUSTED_ORIGINS:
        CSRF_TRUSTED_ORIGINS.append(origin)


# Installed applications
INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'django.contrib.humanize',
    'core',
]


# Middleware
MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.locale.LocaleMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'core.middleware.ScheduledJobsMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]


ROOT_URLCONF = 'sanjeevaniweb.urls'


# Templates
TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'django.template.context_processors.i18n',
                'core.context_processors.site_context',
            ],
        },
    },
]


WSGI_APPLICATION = 'sanjeevaniweb.wsgi.application'


# =====================================================
# DATABASE CONFIGURATION - SUPABASE POSTGRESQL
# =====================================================

DB_SSL_REQUIRE = config(
    'DB_SSL_REQUIRE',
    default=True,
    cast=bool
)

DB_POOLER_MODE = config(
    'DB_POOLER_MODE',
    default=False,
    cast=bool
)

# Read DATABASE_URL from .env
_database_url = config(
    'DATABASE_URL',
    default=f"sqlite:///{BASE_DIR / 'db.sqlite3'}"
)

_db_config = dj_database_url.parse(
    _database_url,
    conn_max_age=600,
    conn_health_checks=True,
)

if _db_config.get('ENGINE', '').endswith('postgresql'):

    _options = _db_config.setdefault('OPTIONS', {})

    if DB_SSL_REQUIRE and 'sslmode' not in _options:
        _options['sslmode'] = 'require'

    # Transaction pooler compatibility
    if DB_POOLER_MODE or str(_db_config.get('PORT', '')) == '6543':
        _db_config['DISABLE_SERVER_SIDE_CURSORS'] = True
        _db_config['CONN_MAX_AGE'] = 0

DATABASES = {
    'default': _db_config
}


# Password validation
AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME':
        'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'
    },
    {
        'NAME':
        'django.contrib.auth.password_validation.MinimumLengthValidator'
    },
    {
        'NAME':
        'django.contrib.auth.password_validation.CommonPasswordValidator'
    },
    {
        'NAME':
        'django.contrib.auth.password_validation.NumericPasswordValidator'
    },
]


# Internationalization
LANGUAGE_CODE = 'en'
TIME_ZONE = 'Asia/Kolkata'

USE_I18N = True
USE_L10N = True
USE_TZ = True

from django.utils.translation import gettext_lazy as _

LANGUAGES = [
    ('en', _('English')),
    ('ml', _('മലയാളം')),
]

LOCALE_PATHS = [
    BASE_DIR / 'locale'
]


# Static files
STATIC_URL = '/static/'

STATICFILES_DIRS = [
    BASE_DIR / 'static'
]

STATIC_ROOT = BASE_DIR / 'staticfiles'

STORAGES = {
    'default': {
        'BACKEND': 'django.core.files.storage.FileSystemStorage'
    },
    'staticfiles': {
        'BACKEND':
        'whitenoise.storage.CompressedManifestStaticFilesStorage'
    },
}


# Media files
MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'


DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'


# Login settings
LOGIN_URL = '/login/'
LOGIN_REDIRECT_URL = '/'
LOGOUT_REDIRECT_URL = '/'


# Email configuration
EMAIL_HOST = config('EMAIL_HOST', default='')
EMAIL_PORT = config('EMAIL_PORT', default=587, cast=int)
EMAIL_USE_TLS = config('EMAIL_USE_TLS', default=True, cast=bool)

EMAIL_HOST_USER = config('EMAIL_HOST_USER', default='')
EMAIL_HOST_PASSWORD = config('EMAIL_HOST_PASSWORD', default='')

DEFAULT_FROM_EMAIL = config(
    'DEFAULT_FROM_EMAIL',
    default='Sanjeevani Blood Donation Network <noreply@sanjeevani.kerala>'
)

EMAIL_BACKEND = config(
    'EMAIL_BACKEND',
    default=(
        'django.core.mail.backends.smtp.EmailBackend'
        if EMAIL_HOST
        else 'django.core.mail.backends.console.EmailBackend'
    ),
)


# Session and security settings
SESSION_COOKIE_AGE = 86400 * 30
ADMIN_SESSION_AGE_SECONDS = config('ADMIN_SESSION_AGE_SECONDS', default=1800, cast=int)
SESSION_SAVE_EVERY_REQUEST = True

SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = 'Lax'
CSRF_COOKIE_SAMESITE = 'Lax'

SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = 'DENY'
REFERRER_POLICY = 'strict-origin-when-cross-origin'


if not DEBUG:

    SECURE_PROXY_SSL_HEADER = (
        'HTTP_X_FORWARDED_PROTO',
        'https'
    )

    SECURE_SSL_REDIRECT = config(
        'SECURE_SSL_REDIRECT',
        default=True,
        cast=bool
    )

    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True

    SECURE_HSTS_SECONDS = 31536000
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True


# Authentication
AUTH_USER_MODEL = 'auth.User'


# Logging
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,

    'formatters': {
        'standard': {
            'format':
            '%(asctime)s [%(levelname)s] %(name)s: %(message)s',
        },
    },

    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
            'formatter': 'standard',
        },
    },

    'root': {
        'handlers': ['console'],
        'level': 'INFO',
    },

    'loggers': {
        'django.security': {
            'handlers': ['console'],
            'level': 'WARNING',
            'propagate': False,
        },
    },
}


# Google Maps
GOOGLE_MAPS_API_KEY = config(
    'GOOGLE_MAPS_API_KEY',
    default=''
)


# Web Push notifications (VAPID)
VAPID_PUBLIC_KEY = config(
    'VAPID_PUBLIC_KEY',
    default=''
)

VAPID_PRIVATE_KEY = config(
    'VAPID_PRIVATE_KEY',
    default=''
)

VAPID_CLAIM_EMAIL = config(
    'VAPID_CLAIM_EMAIL',
    default='mailto:admin@example.com'
)


# Scheduled jobs
RUN_JOBS_IN_REQUEST = config(
    'RUN_JOBS_IN_REQUEST',
    default=True,
    cast=bool
)

JOBS_MIN_INTERVAL_SECONDS = 600

# --- Storage, OCR, and upload settings ---
import os
from pathlib import Path

UPLOADS_BACKEND = config("UPLOADS_BACKEND", default="supabase").strip().lower()
PROFILE_PHOTO_MAX_BYTES = config("PROFILE_PHOTO_MAX_MB", default=5, cast=int) * 1024 * 1024
ID_PROOF_MAX_BYTES = config("ID_PROOF_MAX_MB", default=5, cast=int) * 1024 * 1024
SIGNED_URL_TTL_SECONDS = config("SIGNED_URL_TTL_SECONDS", default=60, cast=int)
LOCAL_PRIVATE_UPLOAD_ROOT = Path(__file__).resolve().parent.parent / "private_uploads"
SUPABASE_URL = config("SUPABASE_URL", default="")
SUPABASE_SERVICE_ROLE_KEY = config("SUPABASE_SERVICE_ROLE_KEY", default="")
SUPABASE_STORAGE_BUCKET = config("SUPABASE_STORAGE_BUCKET", default="")
SUPABASE_REQUEST_TIMEOUT = 15

OCR_ENABLED = config("OCR_ENABLED", default=True, cast=bool)
DEVICE_TOKEN_COOKIE_NAME = "sanjeevani_device"
DEVICE_TOKEN_MAX_AGE = 365 * 86400
