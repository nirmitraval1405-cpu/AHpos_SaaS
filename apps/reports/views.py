import csv
from datetime import date, timedelta

from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponse
from django.shortcuts import render
from django.utils import timezone

from apps.catalog.views import require_shop
from apps.tenants.models import Store
from .services import REPORT_GROUPS, REPORTS_BY_SLUG, _active_report_store


def _parse_dates(request):
    today = timezone.localdate()
    preset = request.GET.get("preset", "")
    raw_from = request.GET.get("from", "").strip()
    raw_to = request.GET.get("to", "").strip()

    if preset == "today":
        return today, today, "today"
    if preset == "7d":
        return today - timedelta(days=6), today, "7d"
    if preset == "month":
        return today.replace(day=1), today, "month"
    if preset == "all":
        return None, None, "all"

    if raw_from or raw_to:
        start = _safe_date(raw_from)
        end = _safe_date(raw_to)
        return start, end, "custom"

    return today - timedelta(days=29), today, "30d"


def _safe_date(val: str):
    if not val:
        return None
    try:
        return date.fromisoformat(val)
    except ValueError:
        return None


@login_required
def report_index(request):
    return report_detail(request, REPORT_GROUPS[0][2][0][0])


@login_required
def report_detail(request, slug):
    require_shop(request, manage=True, module="reports")
    meta = REPORTS_BY_SLUG.get(slug)
    if not meta:
        raise Http404("Report not found.")

    start_date, end_date, preset = _parse_dates(request)
    active_store = getattr(request, "active_store", None) or Store.for_shop(request.shop)
    token = _active_report_store.set(active_store)
    try:
        data = meta["builder"](request.shop, start_date, end_date)
    finally:
        _active_report_store.reset(token)

    if request.GET.get("export") == "csv":
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="{slug}.csv"'
        writer = csv.writer(response)
        writer.writerow(data["columns"])
        writer.writerows(data["rows"])
        return response

    return render(
        request,
        "reports/detail.html",
        {
            "meta": meta,
            "data": data,
            "groups": REPORT_GROUPS,
            "start_date": start_date.isoformat() if start_date else "",
            "end_date": end_date.isoformat() if end_date else "",
            "preset": preset,
        },
    )
