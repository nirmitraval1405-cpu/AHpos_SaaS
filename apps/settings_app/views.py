from datetime import timedelta
import csv
import json
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import PasswordChangeForm
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.accounts.models import DEFAULT_ROLE_PERMISSIONS, PERMISSION_MODULES, User
from apps.catalog.models import Product
from apps.parties.models import Customer
from apps.sales.models import Sale
from apps.tenants.models import Store
from .forms import (
    AccountProfileForm,
    GeneralSettingsForm,
    IntegrationSettingsForm,
    NotificationSettingsForm,
    StaffUserForm,
    SupportTicketForm,
)
from .models import (
    BackupExportLog,
    BillingInvoice,
    LoginHistory,
    ShopSettings,
    ShopSubscription,
    SubscriptionPlan,
    SupportTicket,
    UserSession,
    _gen_token,
)
from .permissions import PlanLimitError, check_plan_limit, require_module, require_owner
from .services import (
    export_business_json,
    restore_business_json,
    revoke_other_sessions,
    revoke_session,
    track_session,
)
from .totp import generate_secret, provisioning_uri, verify_totp

APP_VERSION = "1.0.0"

SECTIONS = [
    ("general", "General", "sliders-horizontal", "settings"),
    ("account", "Account Settings", "user-cog", None),
    ("users", "User Management", "users", "user_management"),
    ("notifications", "Notifications", "bell", "settings"),
    ("security", "Security", "shield", None),
    ("billing", "Subscription & Billing", "credit-card", "settings"),
    ("integrations", "Integrations", "plug", "settings"),
    ("backup", "Data & Backup", "database", "settings"),
    ("support", "Help & Support", "life-buoy", None),
]


def _json_errors(form):
    return {k: [str(e) for e in v] for k, v in form.errors.items()}


def _can_see_all_users(actor: User) -> bool:
    return actor.role in (User.Role.OWNER, User.Role.ADMIN)


def _actor_branch(shop, actor: User) -> Store:
    return actor.store or Store.for_shop(shop)


def _visible_staff_qs(shop, actor: User):
    qs = User.objects.filter(shop=shop).select_related("store").order_by("id")
    if _can_see_all_users(actor):
        return qs
    branch = _actor_branch(shop, actor)
    branch_q = Q(store=branch) | (Q(store__isnull=True) if branch.includes_legacy() else Q())
    return qs.exclude(role__in=(User.Role.OWNER, User.Role.ADMIN)).filter(branch_q)


def _user_in_actor_scope(shop, actor: User, target: User) -> bool:
    if _can_see_all_users(actor):
        return True
    if target.role in (User.Role.OWNER, User.Role.ADMIN):
        return False
    branch = _actor_branch(shop, actor)
    if target.store_id is None:
        return branch.includes_legacy()
    return target.store_id == branch.pk


def _serialize_staff_user(u: User) -> dict:
    return {
        "id": u.pk,
        "username": u.username,
        "first_name": u.first_name,
        "last_name": u.last_name,
        "full_name": u.get_full_name() or u.username,
        "email": u.email,
        "phone": u.phone,
        "role": u.role,
        "role_label": u.role_label,
        "custom_role_name": u.custom_role_name,
        "store_id": str(u.store_id or ""),
        "store_name": u.store.name if u.store else "All Branches",
        "is_active": u.is_active,
        "last_login": timezone.localtime(u.last_login).strftime("%d %b %Y, %I:%M %p") if u.last_login else "Never",
        "permissions": u.effective_permissions(),
        "initials": u.initials,
    }


@login_required
def settings_index(request, section="general"):
    if getattr(request, "shop", None) is None:
        require_module(request, "settings")
    shop = request.shop
    settings_obj = ShopSettings.for_shop(shop)
    sub = ShopSubscription.for_shop(shop)
    plans = SubscriptionPlan.get_active_catalog()
    perms = request.user.effective_permissions()

    visible_sections = [
        {"key": key, "label": label, "icon": icon}
        for key, label, icon, req_perm in SECTIONS
        if req_perm is None or perms.get(req_perm)
    ]
    allowed_keys = {s["key"] for s in visible_sections}
    if section not in allowed_keys:
        section = visible_sections[0]["key"]

    track_session(request, request.user)
    current_key = request.session.session_key

    staff_users = []
    if perms.get("user_management"):
        staff_users = [_serialize_staff_user(u) for u in _visible_staff_qs(shop, request.user)]
    active_store = getattr(request, "active_store", None) or Store.for_shop(shop)
    can_see_all_branches = _can_see_all_users(request.user)
    if can_see_all_branches:
        stores = list(Store.objects.filter(shop=shop, is_active=True).order_by("-is_main", "id"))
    else:
        stores = [_actor_branch(shop, request.user)]

    sessions = [
        {
            "session_key": s.session_key,
            "device_label": s.device_label or "Browser",
            "ip_address": s.ip_address or "—",
            "last_seen": timezone.localtime(s.last_seen).strftime("%d %b %Y, %I:%M %p"),
            "is_current": s.session_key == current_key,
        }
        for s in UserSession.objects.filter(user=request.user).order_by("-last_seen")
    ]
    login_logs = LoginHistory.objects.filter(user=request.user)[:20]
    from apps.platform_admin.models import ImpersonationSession
    support_sessions = ImpersonationSession.objects.filter(shop=shop).select_related("operator")[:15]
    invoices = BillingInvoice.objects.filter(shop=shop)[:20]
    backups = BackupExportLog.objects.filter(shop=shop).select_related("user")[:15]
    tickets = SupportTicket.objects.filter(shop=shop).select_related("user")[:15]

    totp_uri = (
        provisioning_uri(request.user.totp_secret, request.user.username)
        if request.user.totp_secret
        else ""
    )

    return render(
        request,
        "settings_app/index.html",
        {
            "active_section": section,
            "sections": visible_sections,
            "shop": shop,
            "shop_settings": settings_obj,
            "general_form": GeneralSettingsForm(instance=settings_obj),
            "notification_form": NotificationSettingsForm(instance=settings_obj),
            "integration_form": IntegrationSettingsForm(instance=settings_obj),
            "support_form": SupportTicketForm(),
            "permission_modules": PERMISSION_MODULES,
            "role_choices": (
                User.Role.choices
                if can_see_all_branches
                else [(v, l) for v, l in User.Role.choices if v not in (User.Role.OWNER, User.Role.ADMIN)]
            ),
            "default_role_perms_json": json.dumps(DEFAULT_ROLE_PERMISSIONS),
            "staff_users_json": json.dumps(staff_users),
            "stores": stores,
            "active_store": active_store,
            "can_see_all_branches": can_see_all_branches,
            "subscription": sub,
            "plans": plans,
            "invoices": invoices,
            "sessions": sessions,
            "login_logs": login_logs,
            "support_sessions": support_sessions,
            "support_access_active": settings_obj.is_support_access_active(),
            "backups": backups,
            "tickets": tickets,
            "totp_uri": totp_uri,
            "app_version": APP_VERSION,
            "is_owner": request.user.role == User.Role.OWNER,
            "user_perms": perms,
            "product_count": Product.objects.filter(shop=shop).count(),
            "user_count": User.objects.filter(shop=shop, is_active=True).count(),
        },
    )


@login_required
@require_POST
def save_general(request):
    require_module(request, "settings")
    settings_obj = ShopSettings.for_shop(request.shop)
    old_lang = settings_obj.language
    form = GeneralSettingsForm(request.POST, instance=settings_obj)
    if not form.is_valid():
        return JsonResponse({"error": "Please fix the highlighted fields.", "errors": _json_errors(form)}, status=400)
    obj = form.save()
    return JsonResponse({
        "message": "General settings saved.",
        "theme": obj.theme,
        "currency_symbol": obj.currency_symbol,
        "time_zone": obj.time_zone,
        "language": obj.language,
        "language_changed": old_lang != obj.language,
    })


@login_required
@require_POST
def save_account(request):
    if getattr(request, "shop", None) is None:
        require_module(request, "settings")
    form = AccountProfileForm(request.POST, request.FILES, user=request.user, shop=request.shop)
    if not form.is_valid():
        return JsonResponse({"error": "Please check your profile inputs.", "errors": _json_errors(form)}, status=400)

    d = form.cleaned_data
    user = request.user
    user.first_name = d["first_name"].strip()
    user.last_name = d["last_name"].strip()
    user.username = d["username"]
    user.email = d["email"].strip()
    user.phone = d["phone"].strip()
    if d.get("remove_avatar") and user.avatar:
        user.avatar.delete(save=False)
        user.avatar = ""
    if d.get("avatar"):
        user.avatar = d["avatar"]
    user.save()

    if user.role == User.Role.OWNER:
        request.shop.name = d["business_name"].strip()
        request.shop.save(update_fields=["name"])

    return JsonResponse({
        "message": "Account details updated.",
        "avatar_url": user.avatar.url if user.avatar else "",
        "full_name": user.get_full_name() or user.username,
        "shop_name": request.shop.name,
    })


@login_required
@require_POST
def change_password(request):
    form = PasswordChangeForm(request.user, request.POST)
    if not form.is_valid():
        return JsonResponse({"error": "Unable to update password.", "errors": _json_errors(form)}, status=400)
    user = form.save()
    update_session_auth_hash(request, user)
    return JsonResponse({"message": "Password changed successfully."})


@login_required
@require_POST
def save_notifications(request):
    require_module(request, "settings")
    settings_obj = ShopSettings.for_shop(request.shop)
    form = NotificationSettingsForm(request.POST, instance=settings_obj)
    if not form.is_valid():
        return JsonResponse({"error": "Invalid notification settings."}, status=400)
    form.save()
    return JsonResponse({"message": "Notification preferences saved."})


@login_required
@require_POST
def save_integrations(request):
    require_module(request, "settings")
    settings_obj = ShopSettings.for_shop(request.shop)
    existing_token = settings_obj.wa_cloud_access_token
    form = IntegrationSettingsForm(request.POST, instance=settings_obj)
    if not form.is_valid():
        return JsonResponse({"error": "Please check integration fields.", "errors": _json_errors(form)}, status=400)
    saved = form.save(commit=False)
    if not (form.cleaned_data.get("wa_cloud_access_token") or "").strip():
        saved.wa_cloud_access_token = existing_token
    saved.save()
    return JsonResponse({"message": "Integration settings saved."})


@login_required
@require_POST
def rotate_integration_keys(request):
    require_module(request, "settings")
    settings_obj = ShopSettings.for_shop(request.shop)
    target = request.POST.get("target", "api")
    if target == "webhook":
        settings_obj.webhook_secret = _gen_token()
        settings_obj.save(update_fields=["webhook_secret"])
        return JsonResponse({"message": "Webhook secret rotated.", "webhook_secret": settings_obj.webhook_secret})
    settings_obj.api_key = _gen_token()
    settings_obj.save(update_fields=["api_key"])
    return JsonResponse({"message": "API key regenerated.", "api_key": settings_obj.api_key})


@login_required
@require_POST
def manage_staff_user(request):
    require_module(request, "user_management")
    shop = request.shop
    payload = json.loads(request.body)
    action = payload.get("action", "save")

    can_all = _can_see_all_users(request.user)

    if action == "reset_password":
        target = get_object_or_404(User, pk=payload.get("id"), shop=shop)
        if not _user_in_actor_scope(shop, request.user, target):
            return JsonResponse({"error": "You can only manage users in your own branch."}, status=403)
        if target.role == User.Role.OWNER and request.user.role != User.Role.OWNER:
            return JsonResponse({"error": "Only an owner can reset an owner's password."}, status=403)
        pwd = payload.get("password") or ""
        try:
            validate_password(pwd, target)
        except ValidationError as e:
            return JsonResponse({"error": " ".join(e.messages)}, status=400)
        target.set_password(pwd)
        target.save(update_fields=["password"])
        return JsonResponse({"message": f"Password reset for {target.username}."})

    if action == "delete":
        target = get_object_or_404(User, pk=payload.get("id"), shop=shop)
        if not _user_in_actor_scope(shop, request.user, target):
            return JsonResponse({"error": "You can only manage users in your own branch."}, status=403)
        if target.pk == request.user.pk:
            return JsonResponse({"error": "You cannot delete your own active account."}, status=400)
        if target.role == User.Role.OWNER and User.objects.filter(shop=shop, role=User.Role.OWNER, is_active=True).count() <= 1:
            return JsonResponse({"error": "At least one active owner is required."}, status=400)
        target.delete()
        return JsonResponse({"message": "User deleted.", "users": [_serialize_staff_user(u) for u in _visible_staff_qs(shop, request.user)]})

    uid = payload.get("id")
    target = get_object_or_404(User, pk=uid, shop=shop) if uid else None
    if target is not None and not _user_in_actor_scope(shop, request.user, target):
        return JsonResponse({"error": "You can only manage users in your own branch."}, status=403)
    if target is None:
        try:
            check_plan_limit(shop, "users")
        except PlanLimitError as e:
            return JsonResponse({"error": str(e)}, status=403)

    if payload.get("role") == User.Role.OWNER and request.user.role != User.Role.OWNER:
        return JsonResponse({"error": "Only an owner can assign the Owner role."}, status=403)
    if not can_all and payload.get("role") in (User.Role.OWNER, User.Role.ADMIN):
        return JsonResponse({"error": "Only owners or admins can assign Owner or Admin roles."}, status=403)

    form = StaffUserForm(payload, shop=shop, instance=target)
    if not form.is_valid():
        return JsonResponse({"error": "Please fix the user details.", "errors": _json_errors(form)}, status=400)

    d = form.cleaned_data
    if target and target.pk == request.user.pk and not d["is_active"]:
        return JsonResponse({"error": "You cannot deactivate your own account."}, status=400)

    raw_store_id = payload.get("store_id")
    if can_all:
        if raw_store_id not in (None, "", "all"):
            assigned_store = Store.objects.filter(shop=shop, pk=raw_store_id, is_active=True).first()
            if assigned_store is None:
                return JsonResponse({"error": "Selected branch was not found."}, status=400)
        elif d["role"] in (User.Role.OWNER, User.Role.ADMIN):
            assigned_store = None
        else:
            assigned_store = getattr(request, "active_store", None) or Store.for_shop(shop)
    else:
        actor_branch = _actor_branch(shop, request.user)
        if raw_store_id not in (None, "", str(actor_branch.pk)):
            return JsonResponse({"error": "You can only add or edit users for your own branch."}, status=403)
        assigned_store = actor_branch

    with transaction.atomic():
        if target is None:
            target = User.objects.create_user(
                username=d["username"],
                email=d["email"],
                password=d["password"],
                first_name=d["first_name"],
                last_name=d["last_name"],
                phone=d["phone"],
                shop=shop,
                store=assigned_store,
                role=d["role"],
                custom_role_name=d["custom_role_name"],
                is_active=d["is_active"],
            )
        else:
            target.username = d["username"]
            target.email = d["email"]
            target.first_name = d["first_name"]
            target.last_name = d["last_name"]
            target.phone = d["phone"]
            target.store = assigned_store
            target.role = d["role"]
            target.custom_role_name = d["custom_role_name"]
            target.is_active = d["is_active"]
            if d["password"]:
                target.set_password(d["password"])
        target.module_permissions = form.parse_permissions(payload.get("permissions") or {})
        target.save()

    return JsonResponse({
        "message": "User saved successfully.",
        "users": [_serialize_staff_user(u) for u in _visible_staff_qs(shop, request.user)],
    })


@login_required
@require_POST
def manage_security(request):
    action = request.POST.get("action")
    user = request.user

    if action == "revoke_session":
        key = request.POST.get("session_key", "")
        if key == request.session.session_key:
            return JsonResponse({"error": "Use Sign out to end your current session."}, status=400)
        revoke_session(user, key)
        return JsonResponse({"message": "Session revoked.", "revoked_key": key})

    if action == "logout_all":
        revoke_other_sessions(user, keep_key=request.session.session_key)
        return JsonResponse({"message": "Logged out from all other devices."})

    if action == "totp_setup":
        if not user.totp_secret:
            user.totp_secret = generate_secret()
            user.save(update_fields=["totp_secret"])
        return JsonResponse({
            "secret": user.totp_secret,
            "uri": provisioning_uri(user.totp_secret, user.username),
        })

    if action == "totp_enable":
        code = request.POST.get("code", "")
        if not verify_totp(user.totp_secret, code):
            return JsonResponse({"error": "Invalid 6-digit authenticator code."}, status=400)
        user.two_factor_enabled = True
        user.save(update_fields=["two_factor_enabled"])
        return JsonResponse({"message": "Two-factor authentication enabled.", "enabled": True})

    if action == "totp_disable":
        user.two_factor_enabled = False
        user.totp_secret = ""
        user.save(update_fields=["two_factor_enabled", "totp_secret"])
        return JsonResponse({"message": "Two-factor authentication disabled.", "enabled": False})

    if action == "grant_support_access":
        require_owner(request)
        shop = request.shop
        settings_obj = ShopSettings.for_shop(shop)
        try:
            hours = int(request.POST.get("hours") or 24)
        except ValueError:
            hours = 24
        allow_financials = request.POST.get("allow_financials") in ("1", "true", "on")
        notify_email = request.POST.get("notify_email", "1") in ("1", "true", "on")
        code = settings_obj.grant_support_access(hours=hours, allow_financials=allow_financials)
        settings_obj.support_notify_email = notify_email
        settings_obj.save(update_fields=["support_notify_email"])
        return JsonResponse({
            "message": "Temporary support access granted. Share the code with AHPOS support.",
            "active": True,
            "code": code,
            "allow_financials": settings_obj.support_allow_financials,
            "notify_email": settings_obj.support_notify_email,
            "expires_at": timezone.localtime(settings_obj.support_access_expires_at).strftime("%d %b %Y, %I:%M %p"),
        })

    if action == "revoke_support_access":
        require_owner(request)
        shop = request.shop
        settings_obj = ShopSettings.for_shop(shop)
        settings_obj.revoke_support_access()
        from apps.platform_admin.services import revoke_shop_impersonations
        revoked_count = revoke_shop_impersonations(shop, actor=user, request=request)
        return JsonResponse({
            "message": f"Support access locked immediately ({revoked_count} active session(s) terminated).",
            "active": False,
        })

    return JsonResponse({"error": "Unknown security action."}, status=400)


@login_required
@require_POST
def update_subscription(request):
    require_owner(request)
    shop = request.shop
    sub = ShopSubscription.for_shop(shop)
    action = request.POST.get("action", "change")

    if action == "cancel":
        sub.status = ShopSubscription.Status.CANCELED
        sub.canceled_at = timezone.now()
        sub.save(update_fields=["status", "canceled_at"])
        return JsonResponse({"message": "Subscription canceled.", "status": sub.get_status_display()})

    plan_code = request.POST.get("plan", sub.plan.code)
    cycle = request.POST.get("billing_cycle", sub.billing_cycle)
    if cycle not in (ShopSubscription.Cycle.MONTHLY, ShopSubscription.Cycle.YEARLY):
        return JsonResponse({"error": "Invalid billing cycle."}, status=400)

    plan = get_object_or_404(SubscriptionPlan, code=plan_code, is_active=True)
    active_users = User.objects.filter(shop=shop, is_active=True).count()
    total_products = Product.objects.filter(shop=shop).count()
    if active_users > plan.max_users:
        return JsonResponse({"error": f"Cannot switch to {plan.name}: you have {active_users} active users (limit {plan.max_users})."}, status=400)
    if total_products > plan.max_products:
        return JsonResponse({"error": f"Cannot switch to {plan.name}: you have {total_products} products (limit {plan.max_products})."}, status=400)

    days = 365 if cycle == ShopSubscription.Cycle.YEARLY else 30
    amount = plan.yearly_price if cycle == ShopSubscription.Cycle.YEARLY else plan.monthly_price

    with transaction.atomic():
        sub.plan = plan
        sub.billing_cycle = cycle
        sub.status = ShopSubscription.Status.ACTIVE
        sub.canceled_at = None
        sub.renews_at = timezone.localdate() + timedelta(days=days)
        sub.save()

        inv_count = BillingInvoice.objects.filter(shop=shop).count() + 1
        BillingInvoice.objects.create(
            shop=shop,
            subscription=sub,
            invoice_no=f"SUB-{shop.pk:03d}-{inv_count:04d}",
            plan_name=plan.name,
            billing_cycle=cycle,
            amount=amount,
            status="free" if amount == 0 else "recorded",
        )

    return JsonResponse({
        "message": f"Subscription updated to {plan.name} ({cycle}).",
        "plan_name": plan.name,
        "status": sub.get_status_display(),
        "renews_at": sub.renews_at.strftime("%d %b %Y"),
    })


@login_required
def billing_invoice_view(request, pk):
    require_module(request, "settings")
    inv = get_object_or_404(BillingInvoice, pk=pk, shop=request.shop)
    return render(request, "settings_app/invoice.html", {"inv": inv, "shop": request.shop})


@login_required
def export_backup(request, kind):
    require_module(request, "settings")
    shop = request.shop

    if kind == "json":
        bundle = export_business_json(shop, request.user)
        resp = HttpResponse(json.dumps(bundle, indent=2, default=str), content_type="application/json")
        resp["Content-Disposition"] = f'attachment; filename="ahpos-backup-{shop.pk}.json"'
        return resp

    resp = HttpResponse(content_type="text/csv; charset=utf-8")
    resp["Content-Disposition"] = f'attachment; filename="ahpos-{kind}-{shop.pk}.csv"'
    writer = csv.writer(resp)
    count = 0

    if kind == "products":
        writer.writerow(["Name", "SKU", "Barcode", "MRP", "Cost Price", "Sale Price", "GST %", "Stock"])
        for p in Product.objects.filter(shop=shop).with_stock().order_by("name"):
            writer.writerow([p.name, p.sku, p.barcode, p.mrp or "", p.cost_price, p.sell_price, p.gst_rate, p.stock])
            count += 1
    elif kind == "customers":
        writer.writerow(["Code", "Name", "Phone", "Email", "GSTIN", "City", "Country", "Active"])
        for c in Customer.objects.filter(shop=shop).order_by("name"):
            writer.writerow([c.code, c.name, c.phone, c.email, c.tax_number, c.city, c.country, c.is_active])
            count += 1
    elif kind == "sales":
        writer.writerow(["Invoice #", "Date", "Customer", "Subtotal", "Discount", "GST", "Total", "Void"])
        for s in Sale.objects.filter(shop=shop).select_related("customer").order_by("-id"):
            writer.writerow([
                s.invoice_no,
                timezone.localtime(s.created_at).strftime("%Y-%m-%d %H:%M"),
                s.customer.name if s.customer else "Walk-in",
                s.subtotal, s.discount, s.tax, s.total, s.is_void,
            ])
            count += 1
    else:
        return JsonResponse({"error": "Unknown export type."}, status=400)

    BackupExportLog.objects.create(shop=shop, user=request.user, kind=f"csv_{kind}", record_count=count)
    return resp


@login_required
@require_POST
def restore_backup(request):
    require_owner(request)
    f = request.FILES.get("backup_file")
    if not f:
        return JsonResponse({"error": "Please select a JSON backup file."}, status=400)
    try:
        summary = restore_business_json(request.shop, f.read(), request.user)
    except ValueError as e:
        return JsonResponse({"error": str(e)}, status=400)
    return JsonResponse({
        "message": f"Restored {summary['products']} products, {summary['customers']} customers, {summary['suppliers']} suppliers.",
        "summary": summary,
    })


@login_required
@require_POST
def submit_support_ticket(request):
    if getattr(request, "shop", None) is None:
        require_module(request, "settings")
    form = SupportTicketForm(request.POST)
    if not form.is_valid():
        return JsonResponse({"error": "Please complete subject and message.", "errors": _json_errors(form)}, status=400)
    ticket = form.save(commit=False)
    ticket.shop = request.shop
    ticket.user = request.user
    ticket.save()
    return JsonResponse({
        "message": "Your request has been submitted.",
        "ticket": {
            "kind": ticket.get_kind_display(),
            "subject": ticket.subject,
            "status": ticket.status,
            "created_at": timezone.localtime(ticket.created_at).strftime("%d %b %Y, %I:%M %p"),
        },
    })
