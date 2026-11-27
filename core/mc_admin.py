"""MC_ADMIN_V1: Director tools for MultiChoice sales -- full history, void with refund, balance rebuild.

Why: a sale deleted in Django admin skips the balance maths, so the staff balance and the weekly totals
stay as if it still existed. Rebuild replays the sales that are left and puts the balance right.
"""
from datetime import timedelta
from decimal import Decimal

from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from core import models as m
from core.utils.decorators import role_required

APPROVERS = ("DIRECTOR", "SUB_DIRECTOR")


def expected_balance(report):
    """Balance the week SHOULD show: opening + funds - cost of every non-voided sale."""
    end = report.week_start_date + timedelta(days=7)
    sales = m.MultiChoiceSale.objects.filter(
        staff=report.staff, branch=report.branch, date__gte=report.week_start_date,
        date__lt=end, is_voided=False)
    spent = sum((s.cost_price for s in sales), Decimal("0"))
    return (report.opening_balance or 0) + (report.additional_funds or 0) - spent


def shown_balance(report):
    last = m.MultiChoiceBalance.objects.filter(weekly_report=report).order_by("-date", "-time", "-id").first()
    if last and last.balance_after_sale is not None:
        return last.balance_after_sale
    return (report.opening_balance or 0) + (report.additional_funds or 0)


def sync_ledger(report, true_balance):
    """Make the latest ledger row (what the dashboards read) equal the true balance."""
    if shown_balance(report) == true_balance:
        return False
    m.MultiChoiceBalance.objects.create(
        weekly_report=report, balance_amount=shown_balance(report), balance_after_sale=true_balance,
        sale_cost_price=0, notes="BALANCE CORRECTED after a sale was voided or removed")
    return True


@role_required(*APPROVERS)
def mc_sales_admin(request):
    g = request.GET
    sales = m.MultiChoiceSale.objects.select_related("staff", "branch", "voided_by").order_by("-date", "-time", "-id")
    staff_id, branch_id, status = g.get("staff", ""), g.get("branch", ""), g.get("status", "")
    date_from, date_to, q = g.get("date_from", ""), g.get("date_to", ""), g.get("q", "").strip()
    if staff_id: sales = sales.filter(staff_id=staff_id)
    if branch_id: sales = sales.filter(branch_id=branch_id)
    if date_from: sales = sales.filter(date__gte=date_from)
    if date_to: sales = sales.filter(date__lte=date_to)
    if status == "active": sales = sales.filter(is_voided=False)
    if status == "voided": sales = sales.filter(is_voided=True)
    if q:
        sales = sales.filter(Q(customer_name__icontains=q) | Q(customer_phone__icontains=q) |
                             Q(iuc_number__icontains=q) | Q(package_type__icontains=q))
    page = Paginator(sales, 50).get_page(g.get("page"))

    reports = m.MultiChoiceWeeklyReport.objects.select_related("staff", "branch").order_by("-week_start_date")
    if staff_id: reports = reports.filter(staff_id=staff_id)
    if branch_id: reports = reports.filter(branch_id=branch_id)
    mismatches = []
    tally = []
    for r in reports[:40]:
        want, have = expected_balance(r), shown_balance(r)
        end = r.week_start_date + timedelta(days=7)
        spent = sum((x.cost_price for x in m.MultiChoiceSale.objects.filter(
            staff=r.staff, branch=r.branch, date__gte=r.week_start_date, date__lt=end, is_voided=False)), Decimal("0"))
        bad = want != have or (r.closing_balance is not None and r.closing_balance != want)
        row = {"report": r, "funds": (r.opening_balance or 0) + (r.additional_funds or 0), "spent": spent,
               "should": want, "shows": have, "diff": want - have, "ok": not bad}
        tally.append(row)
        if bad:
            mismatches.append(row)
    pending = m.MultiChoiceVoidRequest.objects.filter(status="PENDING").select_related("sale", "sale__staff", "sale__branch", "requested_by")
    staff_list = m.User.objects.filter(role="MULTICHOICE").order_by("username")
    from core.models import Branch
    return render(request, "director/mc_sales_admin.html", {
        "page": page, "pending": pending, "mismatches": mismatches, "tally": tally, "staff_list": staff_list,
        "branches": Branch.objects.all(), "staff_id": staff_id, "branch_id": branch_id, "status": status,
        "date_from": date_from, "date_to": date_to, "q": q,
        "qs": "&".join("%s=%s" % (k, v) for k, v in g.items() if k != "page" and v),
    })


@role_required(*APPROVERS)
def mc_rebuild_week(request, report_id):
    from core.views import _recompute_mc_weekly_balance
    report = get_object_or_404(m.MultiChoiceWeeklyReport, pk=report_id)
    back = request.META.get("HTTP_REFERER") or "mc_sales_admin"
    if request.method == "POST":
        before = shown_balance(report)
        _recompute_mc_weekly_balance(report)
        report.refresh_from_db()
        messages.success(request, "%s, week of %s rebuilt from the sales that exist: balance N%s -> N%s%s." % (
            report.staff.username, report.week_start_date.strftime("%d %b"), "{:,.2f}".format(before),
            "{:,.2f}".format(shown_balance(report)),
            (", commission N%s" % "{:,.2f}".format(report.commission or 0)) if report.is_closed else ""))
    return redirect(back)


def _approvers():
    return m.User.objects.filter(role__in=APPROVERS, is_active=True)


def do_void(sale, user, reason):
    """Void a sale and put its cost back on the staff balance. Returns False if it was already void."""
    from core.views import _recompute_mc_weekly_balance
    if sale.is_voided:
        return False
    sale.is_voided = True
    sale.void_reason = reason
    sale.voided_by = user
    sale.voided_at = timezone.now()
    sale.save(update_fields=["is_voided", "void_reason", "voided_by", "voided_at"])
    ws = sale.date - timedelta(days=sale.date.weekday())
    report = m.MultiChoiceWeeklyReport.objects.filter(staff=sale.staff, branch=sale.branch, week_start_date=ws).first()
    if report:
        _recompute_mc_weekly_balance(report)
    return True


@role_required("MULTICHOICE")
def mc_void_request(request, sale_id):
    """Staff asks to delete one of their own sales. A reason is required."""
    sale = get_object_or_404(m.MultiChoiceSale, pk=sale_id, staff=request.user)
    back = request.META.get("HTTP_REFERER") or "multichoice_dashboard"
    if request.method != "POST":
        return redirect(back)
    reason = (request.POST.get("reason") or "").strip()
    if sale.is_voided:
        messages.info(request, "That sale is already deleted.")
    elif len(reason) < 5:
        messages.error(request, "Please write the reason for deleting this sale (at least a few words).")
    elif m.MultiChoiceVoidRequest.objects.filter(sale=sale, status="PENDING").exists():
        messages.info(request, "A delete request for this sale is already waiting for approval.")
    else:
        m.MultiChoiceVoidRequest.objects.create(sale=sale, requested_by=request.user, reason=reason[:500])
        for u in _approvers():
            m.Notification.objects.create(
                recipient=u, notif_type="APPROVAL", title="MultiChoice delete request",
                message="%s wants to delete %s (N%s, %s). Reason: %s" % (
                    request.user.username, sale.customer_name, "{:,.2f}".format(sale.cost_price), sale.date.strftime("%d %b"), reason[:200]),
                link="/director/mc-sales/")
        messages.success(request, "Request sent. The sale stays until the Director or Sub Director approves.")
    return redirect(back)


@role_required(*APPROVERS)
def mc_void_decide(request, pk):
    req = get_object_or_404(m.MultiChoiceVoidRequest, pk=pk)
    back = request.META.get("HTTP_REFERER") or "mc_sales_admin"
    if request.method != "POST" or req.status != "PENDING":
        return redirect(back)
    action = request.POST.get("action")
    note = (request.POST.get("note") or "").strip()[:300]
    sale = req.sale
    if action == "approve":
        do_void(sale, request.user, "Staff request approved: " + req.reason)
        req.status = "APPROVED"
        msg = "Your request to delete %s (N%s) was approved. The amount is back on your balance." % (
            sale.customer_name, "{:,.2f}".format(sale.cost_price))
        messages.success(request, "Approved. %s deleted and N%s refunded to %s." % (
            sale.customer_name, "{:,.2f}".format(sale.cost_price), sale.staff.username))
    elif action == "reject":
        req.status = "REJECTED"
        msg = "Your request to delete %s (N%s) was declined.%s" % (
            sale.customer_name, "{:,.2f}".format(sale.cost_price), (" Note: " + note) if note else "")
        messages.info(request, "Request declined.")
    else:
        return redirect(back)
    req.decided_by, req.decided_at, req.decision_note = request.user, timezone.now(), note
    req.save()
    m.Notification.objects.create(recipient=req.requested_by, notif_type="GENERAL", title="Delete request " + req.status.lower(),
                                  message=msg, link="/multichoice/")
    return redirect(back)
