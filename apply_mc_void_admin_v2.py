#!/usr/bin/env python3
"""MC_ADMIN_V1 + MC_VOID_REQ_V1. Run from the project root:  python apply_mc_void_admin_v2.py
Staff REQUEST deletion of a MultiChoice sale (reason required); Director or Sub Director approves/declines; approval voids the sale
and refunds the balance. Also: Director page with all MultiChoice sales, and a balance rebuild for sales deleted in Django admin.
Includes everything in apply_mc_void_admin.py, so run this one (works whether or not the first was run). Needs a migration (Render runs it). Backups: *.bak.
"""
import os, sys, shutil
ROOT=os.getcwd()
def p(*a): return os.path.join(ROOT,*a)
NEWFILES = {
  'core/mc_admin.py': r'''"""MC_ADMIN_V1: Director tools for MultiChoice sales -- full history, void with refund, balance rebuild.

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
    for r in reports[:60]:
        want, have = expected_balance(r), shown_balance(r)
        if want != have or (r.closing_balance is not None and r.closing_balance != want):
            mismatches.append({"report": r, "should": want, "shows": have, "diff": want - have})

    pending = m.MultiChoiceVoidRequest.objects.filter(status="PENDING").select_related("sale", "sale__staff", "sale__branch", "requested_by")
    staff_list = m.User.objects.filter(role="MULTICHOICE").order_by("username")
    from core.models import Branch
    return render(request, "director/mc_sales_admin.html", {
        "page": page, "pending": pending, "mismatches": mismatches, "staff_list": staff_list,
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
''',
  'core/templatetags/mc_void_tags.py': r'''from django import template
register = template.Library()


@register.filter
def void_state(sale):
    """'PENDING' if a delete request is waiting, 'REJECTED' if the last one was declined, else ''."""
    from core.models import MultiChoiceVoidRequest
    last = MultiChoiceVoidRequest.objects.filter(sale_id=sale.id).order_by("-id").first()
    if last and last.status in ("PENDING", "REJECTED"):
        return last.status
    return ""
''',
  'templates/director/mc_sales_admin.html': r'''{% extends "base.html" %}
{% block content %}
<style>
.card{background:#fff;border:1px solid #e5e7eb;border-radius:10px;padding:1.2rem 1.4rem;margin-bottom:1.2rem}
.data-table{width:100%;border-collapse:collapse;font-size:.83rem}
.data-table th{background:#004F9F;color:#fff;padding:.6rem .8rem;text-align:left}
.data-table td{padding:.55rem .8rem;border-bottom:1px solid #f3f4f6;color:#374151;vertical-align:top}
.f{display:flex;gap:.6rem;flex-wrap:wrap;align-items:flex-end}
.f input,.f select{padding:.45rem .7rem;border:1px solid #d1d5db;border-radius:6px;font-size:.83rem}
.f label{font-size:.75rem;font-weight:600;display:block;margin-bottom:.2rem}
.b{padding:.4rem .8rem;font-size:.8rem;border-radius:6px;border:0;cursor:pointer;font-weight:600;text-decoration:none;display:inline-block}
.bp{background:#004F9F;color:#fff}.bo{border:1px solid #d1d5db;color:#374151;background:#fff}.bd{background:#dc2626;color:#fff}
.tag{padding:.15rem .5rem;border-radius:999px;font-size:.7rem;font-weight:700;background:#fee2e2;color:#991b1b}
</style>
<h2 style="color:#004F9F;margin:0 0 1rem;">MultiChoice Sales: all staff</h2>

{% if pending %}
<div class="card" style="border-left:4px solid #dc2626;">
  <strong>Delete requests waiting for approval ({{ pending|length }})</strong>
  <table class="data-table" style="margin-top:.6rem"><thead><tr><th>Staff</th><th>Sale</th><th>Cost</th><th>Reason given</th><th>Decision</th></tr></thead><tbody>
  {% for r in pending %}<tr>
    <td>{{ r.requested_by.username }}<br><span style="color:#9ca3af;font-size:.72rem">{{ r.requested_at|date:"d M H:i" }}</span></td>
    <td><strong>{{ r.sale.customer_name }}</strong><br><span style="font-size:.72rem;color:#6b7280">{{ r.sale.service_type }} {{ r.sale.package_type }} · {{ r.sale.date|date:"d M Y" }} · IUC {{ r.sale.iuc_number|default:"-" }}</span></td>
    <td>₦{{ r.sale.cost_price|floatformat:2 }}</td><td style="max-width:260px">{{ r.reason }}</td>
    <td><form method="post" action="{% url 'mc_void_decide' r.id %}" style="display:flex;gap:.3rem;flex-wrap:wrap">{% csrf_token %}
      <input name="note" placeholder="Note (optional)" style="padding:.3rem .5rem;border:1px solid #d1d5db;border-radius:6px;font-size:.78rem;width:130px">
      <button name="action" value="approve" class="b bp" onclick="return confirm('Approve: delete this sale and refund ₦{{ r.sale.cost_price|floatformat:2 }}?')">Approve</button>
      <button name="action" value="reject" class="b bo">Decline</button></form></td>
  </tr>{% endfor %}</tbody></table>
</div>
{% endif %}

{% if mismatches %}
<div class="card" style="border-left:4px solid #f59e0b;">
  <strong>Balances that do not match the sales</strong>
  <p style="font-size:.82rem;color:#6b7280;margin:.3rem 0 .8rem;">Usually caused by a sale deleted in Django admin. Rebuild recalculates the week from the sales that still exist (refunds included).</p>
  <table class="data-table"><thead><tr><th>Staff</th><th>Week</th><th>Shows</th><th>Should be</th><th>Difference</th><th></th></tr></thead><tbody>
  {% for x in mismatches %}<tr>
    <td>{{ x.report.staff.username }}</td><td>{{ x.report.week_start_date|date:"d M Y" }}{% if x.report.is_closed %} (closed){% endif %}</td>
    <td>₦{{ x.shows|floatformat:2 }}</td><td><strong>₦{{ x.should|floatformat:2 }}</strong></td><td>₦{{ x.diff|floatformat:2 }}</td>
    <td><form method="post" action="{% url 'mc_rebuild_week' x.report.id %}" onsubmit="return confirm('Rebuild this week from its sales?')">{% csrf_token %}<button class="b bp">Rebuild</button></form></td>
  </tr>{% endfor %}</tbody></table>
</div>
{% endif %}

<div class="card">
  <form method="get" class="f">
    <div><label>Staff</label><select name="staff"><option value="">All</option>{% for s in staff_list %}<option value="{{ s.id }}" {% if staff_id == s.id|stringformat:"s" %}selected{% endif %}>{{ s.username }}</option>{% endfor %}</select></div>
    <div><label>Branch</label><select name="branch"><option value="">All</option>{% for b in branches %}<option value="{{ b.id }}" {% if branch_id == b.id|stringformat:"s" %}selected{% endif %}>{{ b.name }}</option>{% endfor %}</select></div>
    <div><label>From</label><input type="date" name="date_from" value="{{ date_from }}"></div>
    <div><label>To</label><input type="date" name="date_to" value="{{ date_to }}"></div>
    <div><label>Status</label><select name="status"><option value="">All</option><option value="active" {% if status == "active" %}selected{% endif %}>Active</option><option value="voided" {% if status == "voided" %}selected{% endif %}>Voided</option></select></div>
    <div><label>Search</label><input name="q" value="{{ q }}" placeholder="Name, phone, IUC"></div>
    <button class="b bp">Filter</button><a class="b bo" href="{% url 'mc_sales_admin' %}">Clear</a>
  </form>
</div>

<div class="card" style="overflow-x:auto;">
  <table class="data-table"><thead><tr><th>Date</th><th>Staff</th><th>Customer</th><th>IUC</th><th>Package</th><th>Amount</th><th>Cost</th><th>Status / action</th></tr></thead><tbody>
  {% for s in page %}<tr {% if s.is_voided %}style="opacity:.6"{% endif %}>
    <td style="white-space:nowrap">{{ s.date|date:"d M Y" }} {{ s.time|time:"H:i" }}</td>
    <td>{{ s.staff.username }}<br><span style="color:#9ca3af;font-size:.72rem">{{ s.branch.name }}</span></td>
    <td><strong>{{ s.customer_name }}</strong><br><span style="color:#9ca3af;font-size:.72rem">{{ s.customer_phone|default:"" }}</span></td>
    <td>{{ s.iuc_number|default:"—" }}</td><td>{{ s.service_type }} {{ s.package_type }}</td>
    <td>₦{{ s.amount|floatformat:2 }}</td><td>₦{{ s.cost_price|floatformat:2 }}</td>
    <td>{% if s.is_voided %}<span class="tag">VOIDED</span><br><span style="font-size:.72rem">{{ s.void_reason }}{% if s.voided_by %} · {{ s.voided_by.username }}{% endif %}</span>
    {% else %}<form method="post" action="{% url 'void_multichoice_sale' s.id %}" style="display:flex;gap:.3rem" onsubmit="return confirm('Void this sale and refund ₦{{ s.cost_price|floatformat:2 }} to the staff balance?')">{% csrf_token %}<input name="reason" required placeholder="Reason" style="padding:.3rem .5rem;border:1px solid #d1d5db;border-radius:6px;font-size:.78rem;width:130px"><button class="b bd">Void</button></form>{% endif %}</td>
  </tr>{% empty %}<tr><td colspan="8" style="text-align:center;color:#9ca3af;padding:1.5rem">No sales found.</td></tr>{% endfor %}
  </tbody></table>
  {% if page.has_other_pages %}<p style="margin-top:1rem;font-size:.85rem">
    {% if page.has_previous %}<a class="b bo" href="?{{ qs }}&page={{ page.previous_page_number }}">← Prev</a>{% endif %}
    Page {{ page.number }} of {{ page.paginator.num_pages }}
    {% if page.has_next %}<a class="b bo" href="?{{ qs }}&page={{ page.next_page_number }}">Next →</a>{% endif %}</p>{% endif %}
</div>
{% endblock %}
''',
  'core/tests_mc_admin.py': r'''from datetime import timedelta
from decimal import Decimal
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from core import mc_admin
from core.models import Branch, MultiChoiceBalance as B, MultiChoiceSale as S, MultiChoiceWeeklyReport as W, User
from core.views import _recompute_mc_weekly_balance


@override_settings(SECURE_SSL_REDIRECT=False, SESSION_COOKIE_SECURE=False, STORAGES={
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}})
class T(TestCase):
    def setUp(self):
        self.b = Branch.objects.create(name="Nung Udoe")
        self.d = User.objects.create_user("director", password="x", role="DIRECTOR")
        self.mc = User.objects.create_user("Ekemini", password="x", role="MULTICHOICE", branch=self.b)
        today = timezone.localdate()
        self.w = W.objects.create(staff=self.mc, branch=self.b, week_start_date=today - timedelta(days=today.weekday()),
                                  opening_balance=Decimal("100000"))
        self.sales = []
        bal = Decimal("100000")
        for c in (4000, 5000):
            S.objects.create(staff=self.mc, branch=self.b, customer_name="C%d" % c, package_type="X", transaction_type="NEW",
                             cost_price=Decimal(c), amount=Decimal(c + 200), markup_amount=Decimal("200"))
            B.objects.create(weekly_report=self.w, balance_amount=bal, balance_after_sale=bal - c, sale_cost_price=c)
            bal -= c
        self.w.closing_balance = bal; self.w.total_subscriptions = Decimal("9400"); self.w.save()

    def shown(self): return mc_admin.shown_balance(self.w)

    def test_admin_delete_then_rebuild_refunds(self):
        S.objects.get(customer_name="C5000").delete()          # what Django admin does
        self.assertEqual(self.shown(), Decimal("91000"))        # stale: the bug
        self.client.force_login(self.d)
        r = self.client.get(reverse("mc_sales_admin")); self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.context["mismatches"]), 1)
        self.client.post(reverse("mc_rebuild_week", args=[self.w.id]))
        self.w.refresh_from_db()
        self.assertEqual(self.shown(), Decimal("96000"))
        self.assertEqual(self.w.closing_balance, Decimal("96000"))
        self.assertEqual(self.w.total_subscriptions, Decimal("4200"))
        self.assertEqual(len(self.client.get(reverse("mc_sales_admin")).context["mismatches"]), 0)

    def test_director_void_refunds_dashboard_balance(self):
        s = S.objects.get(customer_name="C4000")
        self.client.force_login(self.d)
        self.client.post(reverse("void_multichoice_sale", args=[s.id]), {"reason": "typo"})
        self.assertEqual(self.shown(), Decimal("95000"))
        r = self.client.get(reverse("mc_sales_admin") + "?status=voided")
        self.assertEqual(len(r.context["page"]), 1)

    def test_staff_request_then_director_approves(self):
        from core.models import MultiChoiceVoidRequest as V, Notification
        sd = User.objects.create_user("subdir", password="x", role="SUB_DIRECTOR")
        s = S.objects.get(customer_name="C5000")
        self.client.force_login(self.mc)
        self.assertContains(self.client.get(reverse("multichoice_dashboard")), "request-delete/%d/" % s.id)
        # no reason -> refused, nothing created
        self.client.post(reverse("mc_void_request", args=[s.id]), {"reason": "  "})
        self.assertEqual(V.objects.count(), 0)
        self.client.post(reverse("mc_void_request", args=[s.id]), {"reason": "Wrong IUC number entered"})
        self.assertEqual(V.objects.filter(status="PENDING").count(), 1)
        self.assertTrue(Notification.objects.filter(recipient=sd).exists())
        s.refresh_from_db(); self.assertFalse(s.is_voided)
        self.assertEqual(self.shown(), Decimal("91000"))      # nothing refunded yet
        self.assertContains(self.client.get(reverse("multichoice_dashboard")), "Delete pending")
        # staff cannot void directly any more
        self.assertEqual(self.client.post(reverse("void_multichoice_sale", args=[s.id]), {"reason": "x"}).status_code, 403)
        # sub director approves
        self.client.force_login(sd)
        req = V.objects.get()
        self.assertContains(self.client.get(reverse("mc_sales_admin")), "Wrong IUC number entered")
        self.client.post(reverse("mc_void_decide", args=[req.id]), {"action": "approve"})
        s.refresh_from_db(); req.refresh_from_db()
        self.assertTrue(s.is_voided); self.assertEqual(req.status, "APPROVED"); self.assertEqual(req.decided_by, sd)
        self.assertEqual(self.shown(), Decimal("96000"))
        self.assertTrue(Notification.objects.filter(recipient=self.mc, title__icontains="approved").exists())

    def test_decline_keeps_sale_and_staff_cannot_decide(self):
        from core.models import MultiChoiceVoidRequest as V
        s = S.objects.get(customer_name="C4000")
        self.client.force_login(self.mc)
        self.client.post(reverse("mc_void_request", args=[s.id]), {"reason": "customer changed mind"})
        req = V.objects.get()
        self.assertEqual(self.client.post(reverse("mc_void_decide", args=[req.id]), {"action": "approve"}).status_code, 403)
        self.client.force_login(self.d)
        self.client.post(reverse("mc_void_decide", args=[req.id]), {"action": "reject", "note": "Money was received"})
        s.refresh_from_db(); req.refresh_from_db()
        self.assertFalse(s.is_voided); self.assertEqual(req.status, "REJECTED")
        self.assertEqual(self.shown(), Decimal("91000"))
        self.client.force_login(self.mc)
        self.assertContains(self.client.get(reverse("multichoice_dashboard")), "Delete declined")

    def test_cannot_request_another_staffs_sale(self):
        other = User.objects.create_user("other", password="x", role="MULTICHOICE", branch=self.b)
        s = S.objects.get(customer_name="C4000")
        self.client.force_login(other)
        self.assertEqual(self.client.post(reverse("mc_void_request", args=[s.id]), {"reason": "not mine really"}).status_code, 404)

    def test_staff_cannot_open_director_pages(self):
        self.client.force_login(self.mc)
        self.assertNotEqual(self.client.get(reverse("mc_sales_admin")).status_code, 200)
        self.assertEqual(self.client.post(reverse("mc_rebuild_week", args=[self.w.id])).status_code, 403)
''',
}
MODEL = r'''

class MultiChoiceVoidRequest(models.Model):  # MC_VOID_REQ_V1
    """A MultiChoice staff member asks to delete (void) one of their sales. Nothing changes until a
    Director or Sub Director approves; approving refunds the cost to the staff balance."""
    STATUS = (("PENDING", "Waiting for approval"), ("APPROVED", "Approved"), ("REJECTED", "Declined"))
    sale = models.ForeignKey('MultiChoiceSale', on_delete=models.CASCADE, related_name='void_requests')
    requested_by = models.ForeignKey('User', on_delete=models.CASCADE, related_name='mc_void_requests')
    reason = models.TextField()
    status = models.CharField(max_length=10, choices=STATUS, default="PENDING")
    requested_at = models.DateTimeField(auto_now_add=True)
    decided_by = models.ForeignKey('User', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=300, blank=True, default='')

    class Meta:
        ordering = ['-requested_at']

    def __str__(self):
        return "void %s by %s (%s)" % (self.sale_id, self.requested_by_id, self.status)
'''
MIGRATION = r'''# Generated by Django 5.0.14 on 2026-11-26 12:19

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "__DEP__"),
    ]

    operations = [
        migrations.CreateModel(
            name="MultiChoiceVoidRequest",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("reason", models.TextField()),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("PENDING", "Waiting for approval"),
                            ("APPROVED", "Approved"),
                            ("REJECTED", "Declined"),
                        ],
                        default="PENDING",
                        max_length=10,
                    ),
                ),
                ("requested_at", models.DateTimeField(auto_now_add=True)),
                ("decided_at", models.DateTimeField(blank=True, null=True)),
                (
                    "decision_note",
                    models.CharField(blank=True, default="", max_length=300),
                ),
                (
                    "decided_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "requested_by",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="mc_void_requests",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "sale",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="void_requests",
                        to="core.multichoicesale",
                    ),
                ),
            ],
            options={
                "ordering": ["-requested_at"],
            },
        ),
    ]
'''
PATCHES = [
  ('core/views.py', 'recompute syncs ledger', ['    weekly_report.closing_balance = running_balance\n    weekly_report.total_subscriptions = total_subscriptions\n    if weekly_report.is_closed:'], '    weekly_report.closing_balance = running_balance\n    weekly_report.total_subscriptions = total_subscriptions\n    from core.mc_admin import sync_ledger  # MC_ADMIN_V1\n    sync_ledger(weekly_report, running_balance)\n    if weekly_report.is_closed:'),
  ('core/urls.py', 'import', ['from . import mc_late as mcl  # MC_LATE_V1\n'], 'from . import mc_late as mcl  # MC_LATE_V1\nfrom . import mc_admin as mca  # MC_ADMIN_V1\n'),
  ('templates/director/multichoice_balance.html', 'link', ['<p class="card-title">Weekly Report Balances</p>'], '<p class="card-title">Weekly Report Balances <a href="{% url \'mc_sales_admin\' %}" class="btn-sm btn-outline" style="float:right;">🗂️ All sales, void &amp; rebuild</a></p>'),
  ('templates/base.html', 'sidebar link', ['            <a href="/director/multichoice-balance/" class="sidebar-link">\n                <span class="icon">📺</span> MultiChoice Balances\n            </a>\n'], '            <a href="/director/multichoice-balance/" class="sidebar-link">\n                <span class="icon">📺</span> MultiChoice Balances\n            </a>\n            <a href="{% url \'mc_sales_admin\' %}" class="sidebar-link">{# MC_ADMIN_V1 #}\n                <span class="icon">🗂️</span> MC Sales &amp; Voids\n            </a>\n'),
  ('templates/base.html', 'sidebar subdirector', ['        <a href="{% url \'mc_commission_review\' %}" class="sidebar-link">{# MC_COMMISSION_V2 #}\n            <span class="icon">💳</span> MC Commission\n        </a>\n        <a href="{% url \'catalog_management\' %}" class="sidebar-link">'], '        <a href="{% url \'mc_commission_review\' %}" class="sidebar-link">{# MC_COMMISSION_V2 #}\n            <span class="icon">💳</span> MC Commission\n        </a>\n        <a href="{% url \'mc_sales_admin\' %}" class="sidebar-link">{# MC_ADMIN_V1 #}\n            <span class="icon">🗂️</span> MC Sales &amp; Voids\n        </a>\n        <a href="{% url \'catalog_management\' %}" class="sidebar-link">'),
  ('templates/multichoice_dashboard.html', 'staff request btn today', ['{% endif %}</td>\n            <td style="color:#ef4444;">₦{{ sale.cost_price|floatformat:2 }}</td>\n            <td>\n              <a href="{% url \'invoice_preview\' sale_type=\'MULTICHOICE\' sale_id=sale.id %}" class="btn-sm btn-outline" style="font-size:.72rem;padding:.25rem .55rem;">🧾 Invoice</a>\n            </td>', '{% endif %}</td>\n            <td style="color:#ef4444;">₦{{ sale.cost_price|floatformat:2 }}</td>\n            <td>\n              {% if sale.is_voided %}<span style="background:#fee2e2;color:#991b1b;padding:.15rem .5rem;border-radius:999px;font-size:.7rem;font-weight:700;">VOIDED</span>\n              {% else %}<a href="{% url \'invoice_preview\' sale_type=\'MULTICHOICE\' sale_id=sale.id %}" class="btn-sm btn-outline" style="font-size:.72rem;padding:.25rem .55rem;">🧾 Invoice</a>\n              {% now "Y-m-d" as mc_today %}{% if sale.date|date:"Y-m-d" == mc_today %}\n              <form method="post" action="{% url \'void_multichoice_sale\' sale.id %}" style="display:inline;" onsubmit="var r=prompt(\'Why are you voiding this sale? (required)\');if(!r){return false;}this.reason.value=r;return true;">{% csrf_token %}<input type="hidden" name="reason"><button class="btn-sm" style="background:#dc2626;color:#fff;font-size:.72rem;padding:.25rem .55rem;border:0;border-radius:6px;cursor:pointer;">Void</button></form>{% endif %}{% endif %}\n            </td>'], '{% endif %}</td>\n            <td style="color:#ef4444;">₦{{ sale.cost_price|floatformat:2 }}</td>\n            <td>\n              {% load mc_void_tags %}{% if sale.is_voided %}<span style="background:#fee2e2;color:#991b1b;padding:.15rem .5rem;border-radius:999px;font-size:.7rem;font-weight:700;">VOIDED</span>\n              {% else %}<a href="{% url \'invoice_preview\' sale_type=\'MULTICHOICE\' sale_id=sale.id %}" class="btn-sm btn-outline" style="font-size:.72rem;padding:.25rem .55rem;">🧾 Invoice</a>\n              {% with vs=sale|void_state %}{% if vs == "PENDING" %}<span style="background:#fef3c7;color:#92400e;padding:.15rem .5rem;border-radius:999px;font-size:.7rem;font-weight:700;">Delete pending</span>\n              {% else %}{% if vs == "REJECTED" %}<span style="color:#991b1b;font-size:.68rem;">Delete declined</span>{% endif %}\n              <form method="post" action="{% url \'mc_void_request\' sale.id %}" style="display:inline;" onsubmit="var r=prompt(\'Why should this sale be deleted? (required, the Director will see this)\');if(!r||r.trim().length<5){alert(\'Please give a proper reason.\');return false;}this.reason.value=r;return true;">{% csrf_token %}<input type="hidden" name="reason"><button class="btn-sm" style="background:#dc2626;color:#fff;font-size:.72rem;padding:.25rem .55rem;border:0;border-radius:6px;cursor:pointer;">Request delete</button></form>{% endif %}{% endwith %}{% endif %}\n            </td>'),
  ('templates/multichoice_dashboard.html', 'staff request btn all', ['            <td>₦{{ sale.amount|floatformat:2 }}</td>\n            <td style="color:#ef4444;">₦{{ sale.cost_price|floatformat:2 }}</td>\n            <td>\n              <a href="{% url \'invoice_preview\' sale_type=\'MULTICHOICE\' sale_id=sale.id %}" class="btn-sm btn-outline" style="font-size:.72rem;padding:.25rem .55rem;">🧾 Invoice</a>\n            </td>', '            <td>₦{{ sale.amount|floatformat:2 }}</td>\n            <td style="color:#ef4444;">₦{{ sale.cost_price|floatformat:2 }}</td>\n            <td>\n              {% if sale.is_voided %}<span style="background:#fee2e2;color:#991b1b;padding:.15rem .5rem;border-radius:999px;font-size:.7rem;font-weight:700;">VOIDED</span>\n              {% else %}<a href="{% url \'invoice_preview\' sale_type=\'MULTICHOICE\' sale_id=sale.id %}" class="btn-sm btn-outline" style="font-size:.72rem;padding:.25rem .55rem;">🧾 Invoice</a>\n              {% now "Y-m-d" as mc_today %}{% if sale.date|date:"Y-m-d" == mc_today %}\n              <form method="post" action="{% url \'void_multichoice_sale\' sale.id %}" style="display:inline;" onsubmit="var r=prompt(\'Why are you voiding this sale? (required)\');if(!r){return false;}this.reason.value=r;return true;">{% csrf_token %}<input type="hidden" name="reason"><button class="btn-sm" style="background:#dc2626;color:#fff;font-size:.72rem;padding:.25rem .55rem;border:0;border-radius:6px;cursor:pointer;">Void</button></form>{% endif %}{% endif %}\n            </td>'], '            <td>₦{{ sale.amount|floatformat:2 }}</td>\n            <td style="color:#ef4444;">₦{{ sale.cost_price|floatformat:2 }}</td>\n            <td>\n              {% load mc_void_tags %}{% if sale.is_voided %}<span style="background:#fee2e2;color:#991b1b;padding:.15rem .5rem;border-radius:999px;font-size:.7rem;font-weight:700;">VOIDED</span>\n              {% else %}<a href="{% url \'invoice_preview\' sale_type=\'MULTICHOICE\' sale_id=sale.id %}" class="btn-sm btn-outline" style="font-size:.72rem;padding:.25rem .55rem;">🧾 Invoice</a>\n              {% with vs=sale|void_state %}{% if vs == "PENDING" %}<span style="background:#fef3c7;color:#92400e;padding:.15rem .5rem;border-radius:999px;font-size:.7rem;font-weight:700;">Delete pending</span>\n              {% else %}{% if vs == "REJECTED" %}<span style="color:#991b1b;font-size:.68rem;">Delete declined</span>{% endif %}\n              <form method="post" action="{% url \'mc_void_request\' sale.id %}" style="display:inline;" onsubmit="var r=prompt(\'Why should this sale be deleted? (required, the Director will see this)\');if(!r||r.trim().length<5){alert(\'Please give a proper reason.\');return false;}this.reason.value=r;return true;">{% csrf_token %}<input type="hidden" name="reason"><button class="btn-sm" style="background:#dc2626;color:#fff;font-size:.72rem;padding:.25rem .55rem;border:0;border-radius:6px;cursor:pointer;">Request delete</button></form>{% endif %}{% endwith %}{% endif %}\n            </td>'),
  ('core/views.py', 'void view approvers', ['    is_director = request.user.role == "DIRECTOR" or request.user.is_superuser\n    is_own_today = (\n        request.user.role == "MULTICHOICE"\n        and sale.staff_id == request.user.id\n        and sale.date == timezone.now().date()\n    )'], '    is_director = request.user.role in ("DIRECTOR", "SUB_DIRECTOR") or request.user.is_superuser  # MC_VOID_REQ_V1\n    is_own_today = False  # staff now ask for deletion and a Director / Sub Director approves'),
  ('core/urls.py', 'routes', ["    path('director/mc-late/', mcl.mc_late_review, name='mc_late_review'),  # MC_LATE_V1\n", "    path('director/mc-late/', mcl.mc_late_review, name='mc_late_review'),  # MC_LATE_V1\n    path('director/mc-sales/', mca.mc_sales_admin, name='mc_sales_admin'),  # MC_ADMIN_V1\n    path('director/mc-rebuild/<int:report_id>/', mca.mc_rebuild_week, name='mc_rebuild_week'),  # MC_ADMIN_V1\n"], "    path('director/mc-late/', mcl.mc_late_review, name='mc_late_review'),  # MC_LATE_V1\n    path('director/mc-sales/', mca.mc_sales_admin, name='mc_sales_admin'),  # MC_ADMIN_V1\n    path('director/mc-rebuild/<int:report_id>/', mca.mc_rebuild_week, name='mc_rebuild_week'),  # MC_ADMIN_V1\n    path('multichoice/request-delete/<int:sale_id>/', mca.mc_void_request, name='mc_void_request'),  # MC_VOID_REQ_V1\n    path('director/mc-void/<int:pk>/decide/', mca.mc_void_decide, name='mc_void_decide'),  # MC_VOID_REQ_V1\n"),
]

if not os.path.exists(p("core","mc_late.py")):
    sys.exit("Run this from the project root (core/mc_late.py not found - apply the late-sales script first). Nothing changed.")
todo=[]
for rel,label,olds,new in PATCHES:
    s=open(p(*rel.split("/")),encoding="utf-8",newline="").read()
    if new in s: continue
    hits=sorted((o for o in olds if s.count(o)==1), key=len, reverse=True)
    if not hits: sys.exit("Anchor '%s' in %s not found cleanly (%d matches). Nothing was changed."%(label,rel,len(hits)))
    todo.append((rel,label,hits[0],new))
models_s=open(p("core","models.py"),encoding="utf-8").read()
need_model="class MultiChoiceVoidRequest" not in models_s
mdir=p("core","migrations")
existing=sorted(f for f in os.listdir(mdir) if f[:4].isdigit() and f.endswith(".py"))
migfile=None
if not any(f.endswith("_mc_void_requests.py") for f in existing):
    migfile="%04d_mc_void_requests.py"%(int(existing[-1][:4])+1); dep=existing[-1][:-3]
for rel,content in NEWFILES.items():
    fp=p(*rel.split("/")); os.makedirs(os.path.dirname(fp),exist_ok=True)
    if not os.path.exists(fp) or open(fp,encoding="utf-8").read()!=content:
        open(fp,"w",encoding="utf-8").write(content); print("wrote",rel)
for rel,label,old,new in todo:
    fp=p(*rel.split("/"))
    if not os.path.exists(fp+".bak"): shutil.copy(fp,fp+".bak")
    s=open(fp,encoding="utf-8",newline="").read()
    open(fp,"w",encoding="utf-8",newline="").write(s.replace(old,new,1)); print("patched",rel,"-",label)
if need_model:
    shutil.copy(p("core","models.py"),p("core","models.py.bak")) if not os.path.exists(p("core","models.py.bak")) else None
    open(p("core","models.py"),"w",encoding="utf-8",newline="").write(models_s.rstrip("\n")+"\n"+MODEL); print("patched core/models.py - void request model")
if migfile:
    open(os.path.join(mdir,migfile),"w",encoding="utf-8").write(MIGRATION.replace("__DEP__",dep)); print("wrote migration",migfile)
print("Done. Run: python manage.py migrate   then commit and push.")