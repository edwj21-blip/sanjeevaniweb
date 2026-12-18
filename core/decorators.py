"""Access-control decorators for Sanjeevani admin views."""
from functools import wraps
from urllib.parse import quote

from django.shortcuts import redirect
from django.urls import reverse


def admin_required(view_func):
    """
    Allow only authenticated, active staff or superuser accounts.
    Anonymous visitors, donors, and receivers are redirected to /admin-login/.
    """
    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        user = getattr(request, 'user', None)
        if user and user.is_authenticated and user.is_active and (user.is_staff or user.is_superuser):
            return view_func(request, *args, **kwargs)
        login_url = reverse('core:admin_login')
        nxt = request.get_full_path()
        if nxt and nxt.startswith('/') and not nxt.startswith('//'):
            return redirect(f'{login_url}?next={quote(nxt)}')
        return redirect(login_url)

    return _wrapped
