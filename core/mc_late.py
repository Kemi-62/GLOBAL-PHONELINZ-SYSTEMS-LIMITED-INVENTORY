"""MC_LATE_V1: forgotten MultiChoice sales entered afterwards, dated to the day they really happened.

Why it is separate from a normal sale: when the subscription was paid, the real MultiChoice wallet was
debited that day. Recording it late must therefore change THAT week's records only (sale date, closing
balance, commission). It must never take the money again from the current week, which already opened
with the real wallet balance.
"""
from datetime import datetime, time, timedelta
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from core import mc_commission as mcc
from core import mc_pricing as mp
from core import models as m
from core.utils.decorators import role_required

MAX_DAYS_BACK = 35
SERVICES = ("DSTV", "GOTV")
TRANSACTIONS = ("NEW", "RENEWAL", "UPGRADE")


def week_start(d):
    return d - timedelta(days=d.weekday())


def clean(post, staff):
    """Validate a form. Returns (data, error)."""
    try:
        sale_date = datetime.strptime((post.get("sale_date") or "").strip(), "%Y-%m-%d").date()
    except ValueError:
        return None, "Choose the date the subscription was really paid."
    today = timezone.localdate()
    if sale_date >= week_start(today):
        return None, "Back-dated entries are for earlier weeks only. For this week, record the sale normally."
    if sale_date < today - timedelta(days=MAX_DAYS_BACK):
        return None, "That date is too old. Back-dated entries go back %d days at most." % MAX_DAYS_BACK
    try:
        cost = Decimal((post.get("cost_price") or "").replace(",", "").strip())
        if cost <= 0 or cost > Decimal("10000000"):
            raise InvalidOperation
    except InvalidOperation:
        return None, "Enter the amount paid to MultiChoice, for example 4500."
    name = (post.get("customer_name") or "").strip()
    pkg = (post.get("package_type") or "").strip()
    if not name or not pkg:
        return None, "Customer name and package are required."
    from core import mc_book as _mb  # MC_BOOK_V1
    if _mb.is_locked(sale_date):
        return None, _mb.lock_message(sale_date)
    pay = _mb.clean_pay(post.get("payment_method"))
    if pay is None:
        return None, "Choose how the customer paid: Cash or Transfer / POS."
    service = post.get("service_type") if post.get("service_type") in SERVICES else "DSTV"
    trans = post.get("transaction_type") if post.get("transaction_type") in TRANSACTIONS else "NEW"
    try:
        months = max(1, min(12, int(post.get("months_paid") or 1)))
    except (TypeError, ValueError):
        months = 1
    report = m.MultiChoiceWeeklyReport.objects.filter(
        staff=staff, week_start_date=week_start(sale_date)).order_by("-id").first()
    if report is None:
        return None, "%s has no weekly report for the week of %s, so there is nothing to add this to." % (
            staff.username, week_start(sale_date).strftime("%d %b %Y"))
    return dict(
        staff=staff, branch=report.branch, sale_date=sale_date, customer_name=name[:150],
        customer_phone=(post.get("customer_phone") or "").strip()[:20] or None,
        iuc_number=(post.get("iuc_number") or "").strip()[:100] or None,
        service_type=service, package_type=pkg[:100], transaction_type=trans, months_paid=months,
        sale_category=mp.clean_category(post.get("sale_category")), cost_price=cost,
        reason=(post.get("reason") or "").strip()[:500], payment_method=pay), None


def _duplicate(data):
    return m.MultiChoiceLateSale.objects.filter(
        staff=data["staff"], sale_date=data["sale_date"], cost_price=data["cost_price"],
        iuc_number=data["iuc_number"], customer_name=data["customer_name"],
        status__in=("PENDING", "APPROVED")).exists()


def _notify(users, title, message, link):
    for u in users:
        m.Notification.objects.create(recipient=u, notif_type="APPROVAL", title=title, message=message, link=link)


def adjust_next_check(report, cost):
    """The next week's start-of-week check compared the real wallet with a closing that did not yet include
    this sale. Re-do that comparison. Returns a short note for the Director."""
    nxt = m.MultiChoiceWeeklyReport.objects.filter(
        staff=report.staff, week_start_date__gt=report.week_start_date).order_by("week_start_date", "id").first()
    if nxt is None:
        return ""
    chk = m.MultiChoiceBalanceCheck.objects.filter(weekly_report=nxt).exclude(status="SKIPPED").exclude(
        actual_balance__isnull=True).order_by("-id").first()
    if chk is None or chk.status == "BASELINE":
        return ""
    label = nxt.week_start_date.strftime("%d %b")
    if chk.status not in ("SHORTAGE", "MATCHED", "COMMISSION"):
        return "The week-start check for the week of %s was already decided (%s). Please review it on MC Commission." % (
            label, chk.get_status_display())
    new_expected = chk.expected_balance - cost
    diff = chk.actual_balance - new_expected
    if abs(diff) <= mcc.TOLERANCE:
        status = "MATCHED"
    elif diff > 0:
        status = "COMMISSION"
    else:
        status = "SHORTAGE"
    old = chk.status
    chk.expected_balance, chk.difference, chk.status = new_expected, diff, status
    chk.note = ((chk.note or "") + " | adjusted for a late sale of N{:,.2f}".format(cost)).strip(" |")[:500]
    chk.save()
    if status == "COMMISSION" and old != "COMMISSION":
        mcc._notify_approvers("MultiChoice commission detected",
                              "%s: after a late sale, N%s more than expected. Open MC Commission to confirm." % (
                                  report.staff.username, "{:,.2f}".format(diff)))
    return "The check for the week of %s changed from %s to %s (difference N%s)." % (
        label, old.title(), chk.get_status_display(), "{:,.2f}".format(diff))


def apply_late(late, approver):
    """Create the real sale for an approved late entry. Returns a note for the Director."""
    from core.views import _recompute_mc_weekly_balance, _upsert_customer
    from core import mc_book as _mb  # MC_BOOK_V1
    if _mb.is_locked(late.sale_date):
        raise ValueError(_mb.lock_message(late.sale_date))
    report = m.MultiChoiceWeeklyReport.objects.filter(
        staff=late.staff, week_start_date=week_start(late.sale_date)).order_by("-id").first()
    if report is None:
        raise ValueError("No weekly report for that week.")
    cost = late.cost_price
    with transaction.atomic():
        amount = mp.amount_for(cost, late.sale_category)
        sale = m.MultiChoiceSale.objects.create(
            staff=late.staff, branch=report.branch, customer_name=late.customer_name,
            customer_phone=late.customer_phone, iuc_number=late.iuc_number, service_type=late.service_type,
            package_type=late.package_type, transaction_type=late.transaction_type, months_paid=late.months_paid,
            sale_category=late.sale_category, markup_amount=mp.markup_for(late.sale_category),
            cost_price=cost, amount=amount, payment_method=late.payment_method)  # MC_BOOK_V1
        m.MultiChoiceSale.objects.filter(pk=sale.pk).update(date=late.sale_date, time=time(12, 0))
        before = report.closing_balance if report.closing_balance is not None else (
            report.opening_balance + report.additional_funds)
        row = m.MultiChoiceBalance.objects.create(
            weekly_report=report, balance_amount=before, balance_after_sale=before - cost, sale_cost_price=cost,
            notes=("LATE ENTRY - %s - %s - %s" % (late.service_type, late.package_type, late.customer_name))[:200])
        m.MultiChoiceBalance.objects.filter(pk=row.pk).update(date=late.sale_date, time=time(23, 59, 59))
        old_closing = before
        _recompute_mc_weekly_balance(report)
        report.refresh_from_db()
        note = "Week of %s: closing N%s -> N%s." % (
            report.week_start_date.strftime("%d %b"), "{:,.2f}".format(old_closing), "{:,.2f}".format(report.closing_balance))
        from core.mc_admin import carry_forward  # MC_CARRY_V1
        extra = (carry_forward(report) + " " + adjust_next_check(report, cost)).strip()
        if late.customer_phone and late.sale_category not in mp.NOT_CUSTOMERS:
            _upsert_customer(phone=late.customer_phone, name=late.customer_name, branch=report.branch,
                             amount=amount, source="MULTICHOICE")
        late.status = "APPROVED"
        late.decided_by = approver
        late.decided_at = timezone.now()
        late.sale = sale
        late.result_note = (note + " " + extra).strip()[:300]
        late.save()
    return late.result_note


# ---------------- views ----------------
@role_required("MULTICHOICE")
def mc_late_staff(request):
    if request.method == "POST":
        data, err = clean(request.POST, request.user)
        if err:
            messages.error(request, err)
        elif _duplicate(data):
            messages.warning(request, "You already sent this one. It was not added twice.")
        else:
            late = m.MultiChoiceLateSale.objects.create(**data)
            _notify(m.User.objects.filter(role="DIRECTOR", is_active=True),
                    "Back-dated MultiChoice sale to approve",
                    "%s forgot to record a sale from %s (N%s, %s)." % (
                        request.user.username, late.sale_date.strftime("%d %b"),
                        "{:,.2f}".format(late.cost_price), late.customer_name), "/director/mc-late/")
            messages.success(request, "Sent to the Director for approval. Nothing changes until it is approved.")
        return redirect("mc_late_staff")
    today = timezone.localdate()
    return render(request, "mc_late_staff.html", {
        "mine": m.MultiChoiceLateSale.objects.filter(staff=request.user)[:30],
        "min_date": today - timedelta(days=MAX_DAYS_BACK),
        "max_date": week_start(today) - timedelta(days=1),
        "mc_markup": mp.MARKUP,
    })


@role_required("DIRECTOR")
def mc_late_review(request):
    today = timezone.localdate()
    return render(request, "director/mc_late.html", {
        "pending": m.MultiChoiceLateSale.objects.filter(status="PENDING").select_related("staff", "branch"),
        "recent": m.MultiChoiceLateSale.objects.exclude(status="PENDING").select_related("staff", "branch")[:40],
        "mc_staff": m.User.objects.filter(role="MULTICHOICE", is_active=True).select_related("branch").order_by("username"),
        "min_date": today - timedelta(days=MAX_DAYS_BACK),
        "max_date": week_start(today) - timedelta(days=1),
        "mc_markup": mp.MARKUP,
    })


@role_required("DIRECTOR")
def mc_late_decide(request, pk):
    if request.method != "POST":
        return redirect("mc_late_review")
    with transaction.atomic():
        late = get_object_or_404(m.MultiChoiceLateSale.objects.select_for_update(), pk=pk)
        if late.status != "PENDING":
            messages.warning(request, "That request was already decided.")
            return redirect("mc_late_review")
        if request.POST.get("action") == "approve":
            try:
                note = apply_late(late, request.user)
            except ValueError as exc:
                messages.error(request, str(exc))
                return redirect("mc_late_review")
            _notify([late.staff], "Back-dated sale approved",
                    "Your late entry for %s (%s) was approved." % (late.customer_name, late.sale_date.strftime("%d %b")), "/multichoice/missed/")
            messages.success(request, "Approved. " + note)
        else:
            late.status = "REJECTED"
            late.decided_by = request.user
            late.decided_at = timezone.now()
            late.decision_note = (request.POST.get("note") or "").strip()[:300]
            late.save()
            _notify([late.staff], "Back-dated sale rejected",
                    "Your late entry for %s was rejected. %s" % (late.customer_name, late.decision_note), "/multichoice/missed/")
            messages.success(request, "Rejected.")
    return redirect("mc_late_review")


@role_required("DIRECTOR")
def mc_late_direct(request):
    """The Director enters a missed sale for a staff member and it is approved straight away."""
    if request.method != "POST":
        return redirect("mc_late_review")
    staff = m.User.objects.filter(pk=request.POST.get("staff") or 0, role="MULTICHOICE").first()
    if staff is None:
        messages.error(request, "Choose a MultiChoice staff member.")
        return redirect("mc_late_review")
    data, err = clean(request.POST, staff)
    if err:
        messages.error(request, err)
        return redirect("mc_late_review")
    if _duplicate(data):
        messages.warning(request, "That exact entry already exists. Not added twice.")
        return redirect("mc_late_review")
    try:
        with transaction.atomic():
            late = m.MultiChoiceLateSale.objects.create(**data)
            note = apply_late(late, request.user)
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect("mc_late_review")
    messages.success(request, "Saved and applied. " + note)
    return redirect("mc_late_review")
