import time

from django.contrib import messages
from django.contrib.auth import logout
from django.shortcuts import redirect
from django.urls import resolve, Resolver404
from django.utils.cache import add_never_cache_headers


class AccountSessionMiddleware:
    ALLOWED_WHEN_FORCED_PASSWORD_CHANGE = {
        "accounts:password_change",
        "accounts:logout",
    }

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.path.startswith(("/static/", "/api/v1/health")):
            return self.get_response(request)
        was_authenticated = request.user.is_authenticated
        if was_authenticated:
            now = time.time()
            started = request.session.get("dms_started_at", now)
            last_activity = request.session.get("dms_last_activity", now)
            if now - started >= 28800 or now - last_activity >= 1800:
                logout(request)
                if hasattr(request, "_messages"):
                    messages.info(request, "Phiên đăng nhập đã hết hạn. Vui lòng đăng nhập lại.")
                response = redirect("accounts:login")
                add_never_cache_headers(response)
                return response
            request.session["dms_started_at"] = started
            request.session["dms_last_activity"] = now
            request.session.set_expiry(min(1800, max(1, int(28800 - (now - started)))))
            try:
                name = resolve(request.path_info).view_name
            except Resolver404:
                name = ""
            if getattr(request.user, "must_change_password", False) and name not in self.ALLOWED_WHEN_FORCED_PASSWORD_CHANGE:
                if hasattr(request, "_messages"):
                    messages.warning(request, "Vui lòng đổi mật khẩu trước khi tiếp tục sử dụng hệ thống.")
                response = redirect("accounts:password_change")
                add_never_cache_headers(response)
                return response

        response = self.get_response(request)
        if was_authenticated or request.user.is_authenticated:
            add_never_cache_headers(response)
        return response
