# core/views_permissions.py
import logging

import pymysql
from django.shortcuts import render, redirect
from django.contrib import messages
from django.urls import reverse
from django.http import HttpResponse, JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods, require_POST

from .auth import check_password, hash_password
from .db_helpers import get_tenant_conn
from .rbac import has_permission, require_permission
from .sms import send_password_change_sms

PASSWORD_CHANGE_FEEDBACK_KEY = "password_change_feedback"
logger = logging.getLogger("project_management")


def _password_change_error(cursor, account, current_password, new_password, confirm_password):
    if not current_password or not new_password or not confirm_password:
        return "Fill in all three password fields."
    if new_password != confirm_password:
        return "The new passwords do not match."
    if len(new_password.encode("utf-8")) > 72:
        return "The new password must be at most 72 bytes."

    valid_password, _ = check_password(current_password, account["password_hash"])
    if not valid_password:
        return "The current password is incorrect."
    if new_password == current_password:
        return "Choose a new password that differs from your current password."

    cursor.execute("SELECT * FROM password_policies LIMIT 1")
    policy = cursor.fetchone() or {}
    min_length = policy.get("min_length")
    if min_length and len(new_password) < int(min_length):
        return f"The new password must be at least {min_length} characters."
    if policy.get("require_number") and not any(ch.isdigit() for ch in new_password):
        return "The new password must contain a number."
    if policy.get("require_upper") and not any(ch.isupper() for ch in new_password):
        return "The new password must contain an uppercase letter."
    if policy.get("require_lower") and not any(ch.islower() for ch in new_password):
        return "The new password must contain a lowercase letter."
    if policy.get("require_symbol") and not any(not ch.isalnum() for ch in new_password):
        return "The new password must contain a symbol."
    return None


@never_cache
@sensitive_post_parameters("current_password", "new_password", "confirm_password")
@require_http_methods(["GET", "HEAD", "POST"])
def change_password_page(request):
    email = (request.session.get("user") or {}).get("email")
    if not email:
        return redirect("login_password")

    if request.method != "POST":
        feedback = request.session.pop(PASSWORD_CHANGE_FEEDBACK_KEY, None) if request.method == "GET" else None
        return render(request, "core/change_password.html", {"change_feedback": feedback})

    current_password = request.POST.get("current_password", "")
    new_password = request.POST.get("new_password", "")
    confirm_password = request.POST.get("confirm_password", "")
    phone = None

    try:
        conn = get_tenant_conn(request)
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT u.id, u.password_hash, m.phone
                FROM users u
                LEFT JOIN members m ON m.email = u.email
                WHERE u.email = %s
                """,
                (email,),
            )
            account = cursor.fetchone()
            if account:
                phone = account["phone"]
                error = _password_change_error(cursor, account, current_password, new_password, confirm_password)
                if error is None:
                    cursor.execute(
                        "UPDATE users SET password_hash = %s WHERE id = %s AND password_hash = %s",
                        (hash_password(new_password), account["id"], account["password_hash"]),
                    )
                    if cursor.rowcount == 1:
                        conn.commit()
                    else:
                        error = "Your account was updated during this request. Please try again."
            else:
                error = "Your account could not be loaded."
    except (pymysql.MySQLError, RuntimeError):
        logger.exception("Password change could not be saved")
        error = "Please try again."

    changed = error is None
    request.session[PASSWORD_CHANGE_FEEDBACK_KEY] = {
        "changed": changed,
        "message": "Your password was changed successfully." if changed else "Your password was not changed.",
        "error": error,
    }
    send_password_change_sms(phone, changed=changed)
    return redirect("change_password")


# --- Roles & Permissions page (list & edit) ---
@require_permission('roles.manage')
def roles_page(request):
    from .rbac import has_permission
    import json
    
    # Keep this page accessible for existing tenants whose Admin role has
    # `roles.manage` but not the newer `roles.view` permission yet.
    if not (has_permission(request, 'roles.manage') or has_permission(request, 'roles.view')):
        return render(request, 'core/Permission_denied.html', status=403)
    
    member_id = request.session.get('member_id')

    conn = get_tenant_conn(request)
    cur = conn.cursor()
    # fetch roles
    cur.execute("SELECT id,name,description,is_builtin,created_at FROM roles ORDER BY is_builtin DESC, name ASC")
    roles = cur.fetchall()
    # fetch permissions grouped
    cur.execute("SELECT id,code,description FROM permissions ORDER BY code")
    permissions = cur.fetchall()
    # fetch role->perm map
    cur.execute("SELECT role_id, permission_id FROM role_permissions")
    rp = cur.fetchall()
    cur.close()
    conn.close()

    rp_map = {}
    for r in rp:
        rp_map.setdefault(r['role_id'], []).append(r['permission_id'])

    # Convert to JSON for JavaScript
    rp_map_json = json.dumps(rp_map)

    return render(request, 'core/roles_page.html', {
        'roles': roles,
        'permissions': permissions,
        'rp_map': rp_map_json
    })


@require_POST
@require_permission('roles.manage')
def roles_save(request):
    member_id = request.session.get('member_id')
    
    # Check if this is a delete action
    action = request.POST.get('action')
    if action == 'delete':
        return roles_delete(request)

    role_id = request.POST.get('role_id')  # empty for create
    name = request.POST.get('name')
    description = request.POST.get('description','')
    permissions = request.POST.getlist('perm')  # list of permission ids

    conn = get_tenant_conn(request)
    cur = conn.cursor()
    if role_id:
        cur.execute("UPDATE roles SET name=%s, description=%s WHERE id=%s", (name, description, role_id))
        # replace mappings
        cur.execute("DELETE FROM role_permissions WHERE role_id=%s", (role_id,))
        for pid in permissions:
            cur.execute("INSERT INTO role_permissions (role_id, permission_id) VALUES (%s,%s)", (role_id, pid))
        messages.success(request, "Role updated.")
    else:
        cur.execute("INSERT INTO roles (name, description, is_builtin) VALUES (%s,%s,0)", (name, description))
        new_rid = cur.lastrowid
        for pid in permissions:
            cur.execute("INSERT INTO role_permissions (role_id, permission_id) VALUES (%s,%s)", (new_rid, pid))
        messages.success(request, "Role created.")
    cur.close()
    conn.close()
    return redirect('roles_page')


@require_POST
@require_permission('roles.manage')
def roles_delete(request):
    member_id = request.session.get('member_id')

    role_id = request.POST.get('role_id')
    conn = get_tenant_conn(request)
    cur = conn.cursor()
    # prevent deleting builtin
    cur.execute("SELECT is_builtin FROM roles WHERE id=%s", (role_id,))
    r = cur.fetchone()
    if not r:
        messages.error(request, "Role not found.")
    elif r['is_builtin']:
        messages.error(request, "Cannot delete builtin role.")
    else:
        cur.execute("DELETE FROM roles WHERE id=%s", (role_id,))
        messages.success(request, "Role deleted.")
    cur.close()
    conn.close()
    return redirect('roles_page')


# --- Access Control page (assign role to project-member) ---
@require_permission('members.manage_roles')
def access_control_page(request):
    from .rbac import has_permission
    
    # Check permission
    if not has_permission(request, 'roles.manage'):
        return render(request, 'core/Permission_denied.html', status=403)
    
    member_id = request.session.get('member_id')
    conn = get_tenant_conn(request)
    cur = conn.cursor()
    # fetch projects & members & roles & current assignments
    cur.execute("SELECT id, name FROM projects ORDER BY name")
    projects = cur.fetchall()
    cur.execute("SELECT id, email, first_name, last_name FROM members ORDER BY email")
    members = cur.fetchall()
    cur.execute("SELECT id, name FROM roles ORDER BY name")
    roles = cur.fetchall()



    # inside access_control_page view (replace existing assignment map construction)
    cur.execute("SELECT project_id, member_id, role_id FROM project_role_assignments")
    assign_rows = cur.fetchall()
    cur.close()
    conn.close()
    # Build a string-keyed map: "projectid,memberid" -> [role_id, ...]
    assign_map = {}
    for a in assign_rows:
        # normalize values to strings (in case cursor returns ints)
        proj = str(a['project_id'])
        mem = str(a['member_id'])
        key = proj + ',' + mem
        assign_map.setdefault(key, []).append(a['role_id'])

    return render(request, 'core/access_control.html', {
        'projects': projects,
        'members': members,
        'roles': roles,
        'assign_map': assign_map
    })


@require_POST
@require_permission('members.manage_roles')
def assign_role(request):
    member_id = request.session.get('member_id')

    project_id = request.POST.get('project_id')
    target_member_id = request.POST.get('member_id')
    role_id = request.POST.get('role_id')
    action = request.POST.get('action')  # 'add' or 'remove'

    conn = get_tenant_conn(request)
    cur = conn.cursor()
    
    if action == 'add':
        # Insert into project_role_assignments
        cur.execute("INSERT IGNORE INTO project_role_assignments (project_id, member_id, role_id, assigned_by) VALUES (%s,%s,%s,%s)",
                    (project_id, target_member_id, role_id, member_id))
        
        # Also update users.role column for display purposes
        cur.execute("SELECT name FROM roles WHERE id=%s", (role_id,))
        role_row = cur.fetchone()
        if role_row:
            role_name = role_row['name']
            cur.execute("UPDATE users SET role=%s WHERE id=%s", (role_name, target_member_id))
        
        messages.success(request, "Role assigned.")
    else:
        # Remove from project_role_assignments
        cur.execute("DELETE FROM project_role_assignments WHERE project_id=%s AND member_id=%s AND role_id=%s",
                    (project_id, target_member_id, role_id))
        
        # Check if user has any other roles, if not, set role to NULL
        cur.execute("SELECT COUNT(*) as count FROM project_role_assignments WHERE member_id=%s", (target_member_id,))
        count_row = cur.fetchone()
        if count_row and count_row['count'] == 0:
            # No more roles, set to NULL
            cur.execute("UPDATE users SET role=NULL WHERE id=%s", (target_member_id,))
        else:
            # User still has other roles, update to the first one found
            cur.execute("""
                SELECT r.name FROM project_role_assignments pra
                JOIN roles r ON pra.role_id = r.id
                WHERE pra.member_id=%s
                LIMIT 1
            """, (target_member_id,))
            role_row = cur.fetchone()
            if role_row:
                cur.execute("UPDATE users SET role=%s WHERE id=%s", (role_row['name'], target_member_id))
        
        messages.success(request, "Role removed.")
    
    cur.close()
    conn.close()
    return redirect('access_control_page')


# --- Password Policy page (tenant-level edit) ---
@require_permission('settings.edit')
def password_policy_page(request):
    member_id = request.session.get('member_id')

    conn = get_tenant_conn(request)
    cur = conn.cursor()
    if request.method == 'POST':
        min_length = int(request.POST.get('min_length',8))
        require_upper = 1 if request.POST.get('require_upper')=='on' else 0
        require_lower = 1 if request.POST.get('require_lower')=='on' else 0
        require_number = 1 if request.POST.get('require_number')=='on' else 0
        require_symbol = 1 if request.POST.get('require_symbol')=='on' else 0

        cur.execute("SELECT COUNT(*) AS c FROM password_policies")
        if cur.fetchone()['c'] == 0:
            cur.execute("INSERT INTO password_policies (min_length, require_upper, require_lower, require_number, require_symbol) VALUES (%s,%s,%s,%s,%s)",
                        (min_length, require_upper, require_lower, require_number, require_symbol))
        else:
            cur.execute("UPDATE password_policies SET min_length=%s, require_upper=%s, require_lower=%s, require_number=%s, require_symbol=%s",
                        (min_length, require_upper, require_lower, require_number, require_symbol))
        messages.success(request, "Password policy updated.")
        cur.close()
        conn.close()
        return redirect('password_policy_page')

    cur.execute("SELECT * FROM password_policies LIMIT 1")
    policy = cur.fetchone()
    cur.close()
    conn.close()
    return render(request, 'core/password_policy.html', {'policy': policy})
