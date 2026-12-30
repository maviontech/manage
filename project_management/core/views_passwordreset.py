import logging
import re
import secrets
from urllib.parse import urlencode

import pymysql
from django.conf import settings
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.core.validators import validate_email
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods

from .auth import hash_password, identify_tenant_by_email
from .db_connector import get_tenant_connection
from .db_helpers import get_tenant_from_master


logger = logging.getLogger("project_management")

RESET_TOKEN_SALT = "core.password_reset"
RESET_TOKEN_MAX_AGE = 3600
LEGACY_TOKEN_PATTERN = re.compile(r"[a-zA-Z0-9_-]{43}")
RESET_REQUEST_TEMPLATE = "core/password_reset_request.html"
RESET_CONFIRM_TEMPLATE = "core/password_reset_confirm.html"
RESET_REQUEST_FEEDBACK_KEY = "password_reset_request_feedback"


def _create_reset_token(tenant, email):
    with get_tenant_connection(tenant) as conn, conn.cursor() as cursor:
        cursor.execute("SELECT id FROM users WHERE email = %s", (email,))
        user = cursor.fetchone()
        if not user:
            return None

        token = secrets.token_urlsafe(32)
        # Keep the UTC wall time used by existing reset rows on both MySQL column types.
        cursor.execute(
            """
            INSERT INTO password_reset_tokens (user_id, token, expires_at)
            VALUES (%s, %s, UTC_TIMESTAMP() + INTERVAL %s SECOND)
            """,
            (user["id"], token, RESET_TOKEN_MAX_AGE),
        )

    return signing.dumps({"tenant_id": tenant["id"], "token": token}, salt=RESET_TOKEN_SALT)


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def password_reset_request_view(request):
    if request.method == "HEAD":
        return render(request, RESET_REQUEST_TEMPLATE)

    feedback = request.session.pop(RESET_REQUEST_FEEDBACK_KEY, {})
    if request.method == "GET":
        return render(request, RESET_REQUEST_TEMPLATE, feedback)

    email = request.POST.get("email", "").strip()
    try:
        validate_email(email)
    except ValidationError:
        return render(request, RESET_REQUEST_TEMPLATE, {"error": "Enter a valid work email."})

    try:
        tenant = identify_tenant_by_email(email)
        token = _create_reset_token(tenant, email) if tenant and tenant.get("db_user") else None
        if token:
            query = urlencode({"token": token})
            reset_url = request.build_absolute_uri(f"{reverse('password_reset_confirm')}?{query}")
            send_mail(
                subject="Password Reset Request - Trackline",
                message=f"Use this link to reset your password. It expires in 1 hour.\n\n{reset_url}",
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[email],
            )
    except (pymysql.MySQLError, OSError):
        logger.exception("Could not send a password reset link")

    request.session[RESET_REQUEST_FEEDBACK_KEY] = {"message": "If that email exists, we sent a reset link."}
    return redirect("password_reset_request")


def _invalid_reset_link(request):
    request.session[RESET_REQUEST_FEEDBACK_KEY] = {
        "error": "This reset link is invalid, expired, or has already been used."
    }
    return redirect("password_reset_request")


@never_cache
@sensitive_post_parameters("password", "confirm", "new_password", "confirm_password", "token")
@require_http_methods(["GET", "HEAD", "POST"])
def password_reset_confirm_view(request):
    link_token = request.POST.get("token") or request.GET.get("token", "")
    legacy_link = LEGACY_TOKEN_PATTERN.fullmatch(link_token) is not None
    if legacy_link:
        token = link_token
        tenant_key = None
        email = (request.POST.get("email") or request.session.get("ident_email") or "").strip()
    else:
        try:
            payload = signing.loads(link_token, salt=RESET_TOKEN_SALT, max_age=RESET_TOKEN_MAX_AGE)
        except signing.BadSignature:
            return _invalid_reset_link(request)
        token = payload["token"]
        tenant_key = payload["tenant_id"]
        email = ""

    context = {"token": link_token, "legacy_link": legacy_link, "email": email}
    if request.method != "POST":
        return render(request, RESET_CONFIRM_TEMPLATE, context)

    password = request.POST.get("password", request.POST.get("new_password", ""))
    confirm = request.POST.get("confirm", request.POST.get("confirm_password", ""))
    if len(password) < 8 or len(password.encode("utf-8")) > 72:
        context["error"] = "Use at least 8 characters and at most 72 bytes for your password."
        return render(request, RESET_CONFIRM_TEMPLATE, context)
    if password != confirm:
        context["error"] = "Passwords do not match."
        return render(request, RESET_CONFIRM_TEMPLATE, context)

    if legacy_link and not email:
        session_tenant = request.session.get("tenant_config") or {}
        tenant_key = (
            session_tenant.get("tenant_id")
            or session_tenant.get("db_name")
            or request.session.get("tenant_db_name")
        )
        if not tenant_key:
            context["error"] = "Enter the work email that received this reset link."
            return render(request, RESET_CONFIRM_TEMPLATE, context)

    try:
        if email:
            validate_email(email)
            tenant = identify_tenant_by_email(email)
        else:
            tenant = get_tenant_from_master(tenant_key)

        if not tenant or not tenant.get("db_user"):
            return _invalid_reset_link(request)

        with get_tenant_connection(tenant) as conn, conn.cursor() as cursor:
            conn.begin()
            cursor.execute(
                """
                SELECT t.id, t.user_id, u.email
                FROM password_reset_tokens t
                JOIN users u ON u.id = t.user_id
                WHERE t.token = %s AND COALESCE(t.used, 0) = 0 AND t.expires_at > UTC_TIMESTAMP()
                FOR UPDATE
                """,
                (token,),
            )
            row = cursor.fetchone()
            if not row or (email and email.casefold() != row["email"].casefold()):
                return _invalid_reset_link(request)

            cursor.execute(
                "UPDATE users SET password_hash = %s WHERE id = %s",
                (hash_password(password), row["user_id"]),
            )
            cursor.execute("UPDATE password_reset_tokens SET used = 1 WHERE id = %s", (row["id"],))
            conn.commit()
    except ValidationError:
        context["error"] = "Enter a valid work email."
        return render(request, RESET_CONFIRM_TEMPLATE, context)
    except pymysql.MySQLError:
        logger.exception("Could not complete a password reset")
        context["error"] = "Password reset is temporarily unavailable. Please try again."
        return render(request, RESET_CONFIRM_TEMPLATE, context, status=503)

    return render(request, RESET_CONFIRM_TEMPLATE, {"message": "Password reset successful. You can now sign in."})
