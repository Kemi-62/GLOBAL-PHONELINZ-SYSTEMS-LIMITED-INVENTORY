#!/usr/bin/env python3
"""MC_LATE_V1. Run from the project root:  python apply_mc_late_sales.py
Back-dated (missed) MultiChoice sales with Director approval. Needs a migration: run `python manage.py migrate`
after it (Render does this itself on deploy). Safe to run twice. Backups: *.bak.
"""
import os, sys, shutil
ROOT = os.getcwd()
def p(*a): return os.path.join(ROOT, *a)
NEWFILES = {
  'core/mc_late.py': r'''"""MC_LATE_V1: forgotten MultiChoice sales entered afterwards, dated to the day they really happened.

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
        reason=(post.get("reason") or "").strip()[:500]), None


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
            cost_price=cost, amount=amount)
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
        extra = adjust_next_check(report, cost)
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
''',
  'templates/mc_late_staff.html': r'''{% extends "base.html" %}
{# MC_LATE_V1 #}
{% block content %}
<style>
.ml-t{font-size:1.3rem;font-weight:700;color:#004F9F;margin:0 0 .3rem}.ml-s{font-size:.85rem;color:#6b7280;margin:0 0 1rem}
.ml-card{background:#fff;border:1px solid #e5e7eb;border-radius:10px;padding:1rem 1.1rem;margin-bottom:1rem;overflow-x:auto}
.ml-row{display:flex;flex-wrap:wrap;gap:.6rem;margin-bottom:.6rem}.ml-row label{flex:1 1 170px;font-size:.78rem;font-weight:600;color:#374151}
.ml-in{display:block;width:100%;margin-top:.2rem;padding:.4rem .5rem;border:1px solid #d1d5db;border-radius:6px;font-size:.85rem;box-sizing:border-box}
.ml-b{padding:.5rem 1rem;border:none;border-radius:6px;font-weight:700;background:#16a34a;color:#fff;cursor:pointer}
.ml-tb{width:100%;border-collapse:collapse;font-size:.82rem}.ml-tb th{background:#004F9F;color:#fff;padding:.5rem .6rem;text-align:left}.ml-tb td{padding:.5rem .6rem;border-bottom:1px solid #f1f5f9}
.ml-note{background:#eff6ff;border-radius:8px;padding:.7rem .9rem;font-size:.82rem;color:#1e3a8a;margin-bottom:1rem}
</style>
<h1 class="ml-t">🕘 Forgot to record a sale?</h1>
<p class="ml-s"><a href="{% url 'multichoice_dashboard' %}">← Back to MultiChoice</a></p>
<div class="ml-note">Use this only for a subscription you already paid in an <b>earlier week</b> but forgot to record. It is saved on the day you choose, and the Director must approve it. It will <b>not</b> take money from this week's balance, because the MultiChoice wallet was already debited when you paid. Sales from this week are recorded normally.</div>
<div class="ml-card"><form method="POST">{% csrf_token %}
  {% include "partials/mc_late_fields.html" %}
  <button class="ml-b" onclick="return confirm('Send this to the Director for approval?')">Send for approval</button>
</form></div>
<div class="ml-card"><b>My requests</b>
  {% if mine %}<table class="ml-tb"><thead><tr><th>Sent</th><th>Sale date</th><th>Customer</th><th>Cost</th><th>Status</th><th>Result</th></tr></thead><tbody>
  {% for l in mine %}<tr><td>{{ l.requested_at|date:"d M H:i" }}</td><td>{{ l.sale_date|date:"d M Y" }}</td><td>{{ l.customer_name }}<br><small>{{ l.package_type }}</small></td><td>₦{{ l.cost_price|floatformat:2 }}</td><td>{{ l.get_status_display }}</td><td>{{ l.decision_note }}</td></tr>{% endfor %}
  </tbody></table>{% else %}<p class="ml-s">Nothing yet.</p>{% endif %}
</div>
{% endblock %}
''',
  'templates/director/mc_late.html': r'''{% extends "base.html" %}
{# MC_LATE_V1 #}
{% block content %}
<style>
.ml-t{font-size:1.3rem;font-weight:700;color:#004F9F;margin:0 0 .3rem}.ml-s{font-size:.85rem;color:#6b7280;margin:0 0 1rem}
.ml-card{background:#fff;border:1px solid #e5e7eb;border-radius:10px;padding:1rem 1.1rem;margin-bottom:1rem;overflow-x:auto}
.ml-row{display:flex;flex-wrap:wrap;gap:.6rem;margin-bottom:.6rem}.ml-row label{flex:1 1 170px;font-size:.78rem;font-weight:600;color:#374151}
.ml-in{display:block;width:100%;margin-top:.2rem;padding:.4rem .5rem;border:1px solid #d1d5db;border-radius:6px;font-size:.85rem;box-sizing:border-box}
.ml-b{padding:.4rem .8rem;border:none;border-radius:6px;font-weight:700;color:#fff;cursor:pointer;font-size:.8rem}.ml-ok{background:#16a34a}.ml-no{background:#dc2626}
.ml-tb{width:100%;border-collapse:collapse;font-size:.82rem}.ml-tb th{background:#004F9F;color:#fff;padding:.5rem .6rem;text-align:left}.ml-tb td{padding:.5rem .6rem;border-bottom:1px solid #f1f5f9;vertical-align:top}
.ml-note{background:#eff6ff;border-radius:8px;padding:.7rem .9rem;font-size:.82rem;color:#1e3a8a;margin-bottom:1rem}
</style>
<h1 class="ml-t">🕘 Missed MultiChoice sales (back-dated)</h1>
<p class="ml-s"><a href="{% url 'mc_commission_review' %}">← MC Commission</a></p>
<div class="ml-note">Approving adds the sale to the week it really happened in, recalculates that week's closing balance and commission, and re-checks the next week's start balance. It never takes the money again from the current week.</div>

<div class="ml-card"><b>Waiting for you ({{ pending|length }})</b>
{% if pending %}<table class="ml-tb"><thead><tr><th>Staff</th><th>Sale date</th><th>Customer</th><th>Package</th><th>Cost</th><th>Why</th><th>Decision</th></tr></thead><tbody>
{% for l in pending %}<tr><td>{{ l.staff.username }}<br><small>{{ l.branch.name }}</small></td><td>{{ l.sale_date|date:"D d M Y" }}</td><td>{{ l.customer_name }}<br><small>{{ l.customer_phone|default:"" }} {{ l.iuc_number|default:"" }}</small></td><td>{{ l.package_type }}<br><small>{{ l.get_sale_category_display|default:l.sale_category }} · {{ l.months_paid }} mo</small></td><td>₦{{ l.cost_price|floatformat:2 }}</td><td>{{ l.reason }}</td>
<td><form method="POST" action="{% url 'mc_late_decide' l.pk %}" style="display:flex;gap:.3rem;flex-wrap:wrap;">{% csrf_token %}
<button class="ml-b ml-ok" name="action" value="approve" onclick="return confirm('Approve and add this to the week of {{ l.sale_date|date:'d M' }}?')">Approve</button>
<input class="ml-in" name="note" placeholder="Reason if rejecting" style="width:150px;margin:0;">
<button class="ml-b ml-no" name="action" value="reject">Reject</button></form></td></tr>{% endfor %}
</tbody></table>{% else %}<p class="ml-s">Nothing waiting.</p>{% endif %}</div>

<div class="ml-card"><b>Enter a missed sale yourself</b> <small>(applied straight away)</small>
<form method="POST" action="{% url 'mc_late_direct' %}" style="margin-top:.6rem;">{% csrf_token %}
<div class="ml-row"><label>Staff *<select class="ml-in" name="staff" required><option value="">Choose staff</option>
{% for u in mc_staff %}<option value="{{ u.pk }}">{{ u.username }}{% if u.branch %} ({{ u.branch.name }}){% endif %}</option>{% endfor %}</select></label></div>
{% include "partials/mc_late_fields.html" %}
<button class="ml-b ml-ok" style="padding:.5rem 1rem;" onclick="return confirm('Save and apply this back-dated sale now?')">Save and apply</button></form></div>

<div class="ml-card"><b>Recent decisions</b>
{% if recent %}<table class="ml-tb"><thead><tr><th>Staff</th><th>Sale date</th><th>Customer</th><th>Cost</th><th>Status</th><th>What changed</th></tr></thead><tbody>
{% for l in recent %}<tr><td>{{ l.staff.username }}</td><td>{{ l.sale_date|date:"d M Y" }}</td><td>{{ l.customer_name }}</td><td>₦{{ l.cost_price|floatformat:2 }}</td><td>{{ l.get_status_display }}</td><td>{{ l.result_note }}{{ l.decision_note }}</td></tr>{% endfor %}
</tbody></table>{% else %}<p class="ml-s">None yet.</p>{% endif %}</div>
{% endblock %}
''',
  'templates/partials/mc_late_fields.html': r'''{# MC_LATE_V1: shared form fields #}
<div class="ml-row">
  <label>Date it was really paid *<input class="ml-in" type="date" name="sale_date" required min="{{ min_date|date:'Y-m-d' }}" max="{{ max_date|date:'Y-m-d' }}"></label>
  <label>Customer name *<input class="ml-in" type="text" name="customer_name" required maxlength="150"></label>
  <label>Phone<input class="ml-in" type="text" name="customer_phone" maxlength="20" placeholder="optional"></label>
  <label>IUC number<input class="ml-in" type="text" name="iuc_number" maxlength="100"></label>
</div>
<div class="ml-row">
  <label>Service *<select class="ml-in" name="service_type" required><option value="DSTV">DSTV</option><option value="GOTV">GOTV</option></select></label>
  <label>Transaction *<select class="ml-in" name="transaction_type" required><option value="NEW">New Subscription</option><option value="RENEWAL">Renewal</option><option value="UPGRADE">Upgrade</option></select></label>
  <label>Months paid *<select class="ml-in" name="months_paid" required><option value="1" selected>1 month</option><option value="2">2 months</option><option value="3">3 months</option><option value="4">4 months</option><option value="5">5 months</option><option value="6">6 months</option><option value="12">12 months</option></select></label>
  <label>Package *<select class="ml-in" name="package_type" required>
    <optgroup label="DSTV"><option value="DSTV STARTER">DSTV STARTER</option><option value="DSTV SELECT">DSTV SELECT</option><option value="DSTV SPORTS">DSTV SPORTS</option><option value="DSTV PREMIUM">DSTV PREMIUM</option></optgroup>
    <optgroup label="GOTV"><option value="GOTV EASY">GOTV EASY</option><option value="GOTV STARTER">GOTV STARTER</option><option value="GOTV SELECT">GOTV SELECT</option><option value="GOTV SPORT">GOTV SPORT</option></optgroup>
  </select></label>
</div>
<div class="ml-row">
  <label>Sale type *<select class="ml-in" name="sale_category" required>
    <option value="CUSTOMER" selected>Customer (cost + ₦{{ mc_markup|floatformat:0 }})</option>
    <option value="ACTIVATION">Activation (at cost)</option><option value="OFFICE">Office subscription (at cost)</option><option value="DIRECTOR">Given by Director (at cost)</option></select></label>
  <label>Amount paid to MultiChoice (₦) *<input class="ml-in" type="number" name="cost_price" step="0.01" min="1" required placeholder="e.g. 4500"></label>
  <label style="flex:2 1 320px;">Why was it missed? *<input class="ml-in" type="text" name="reason" required maxlength="500" placeholder="e.g. forgot on Thursday, paid from MultiChoice app"></label>
</div>
''',
}
MODEL = r'''

class MultiChoiceLateSale(models.Model):  # MC_LATE_V1
    """A MultiChoice sale that was forgotten and is entered afterwards, dated to the day it really happened.
    The wallet was already debited at the time, so approving it changes THAT week's records only."""
    STATUS = (("PENDING", "Waiting for Director"), ("APPROVED", "Approved"), ("REJECTED", "Rejected"))
    staff = models.ForeignKey('User', on_delete=models.CASCADE, related_name='mc_late_sales')
    branch = models.ForeignKey('Branch', on_delete=models.CASCADE)
    sale_date = models.DateField()
    customer_name = models.CharField(max_length=150)
    customer_phone = models.CharField(max_length=20, null=True, blank=True)
    iuc_number = models.CharField(max_length=100, null=True, blank=True)
    service_type = models.CharField(max_length=20, default="DSTV")
    package_type = models.CharField(max_length=100)
    transaction_type = models.CharField(max_length=20, default="NEW")
    months_paid = models.PositiveSmallIntegerField(default=1)
    sale_category = models.CharField(max_length=12, default="CUSTOMER")
    cost_price = models.DecimalField(max_digits=12, decimal_places=2)
    reason = models.TextField(blank=True, default='')
    status = models.CharField(max_length=10, choices=STATUS, default="PENDING")
    requested_at = models.DateTimeField(auto_now_add=True)
    decided_by = models.ForeignKey('User', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=300, blank=True, default='')
    sale = models.ForeignKey('MultiChoiceSale', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    result_note = models.CharField(max_length=300, blank=True, default='')

    class Meta:
        ordering = ['-requested_at']

    def __str__(self):
        return "%s %s %s" % (self.staff_id, self.sale_date, self.customer_name)
'''
MIGRATION = r'''# Generated by Django 5.0.14 on 2026-11-24 20:18

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "__DEP__"),
    ]

    operations = [
        migrations.CreateModel(
            name="MultiChoiceLateSale",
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
                ("sale_date", models.DateField()),
                ("customer_name", models.CharField(max_length=150)),
                (
                    "customer_phone",
                    models.CharField(blank=True, max_length=20, null=True),
                ),
                ("iuc_number", models.CharField(blank=True, max_length=100, null=True)),
                ("service_type", models.CharField(default="DSTV", max_length=20)),
                ("package_type", models.CharField(max_length=100)),
                ("transaction_type", models.CharField(default="NEW", max_length=20)),
                ("months_paid", models.PositiveSmallIntegerField(default=1)),
                ("sale_category", models.CharField(default="CUSTOMER", max_length=12)),
                ("cost_price", models.DecimalField(decimal_places=2, max_digits=12)),
                ("reason", models.TextField(blank=True, default="")),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("PENDING", "Waiting for Director"),
                            ("APPROVED", "Approved"),
                            ("REJECTED", "Rejected"),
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
                    "result_note",
                    models.CharField(blank=True, default="", max_length=300),
                ),
                (
                    "branch",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, to="core.branch"
                    ),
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
                    "sale",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="core.multichoicesale",
                    ),
                ),
                (
                    "staff",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="mc_late_sales",
                        to=settings.AUTH_USER_MODEL,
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
  ('core/models.py', 'append model', '__APPEND__', None),
  ('core/urls.py', 'import', 'from . import mc_commission_views as mcv  # MC_COMMISSION_V2\n', 'from . import mc_commission_views as mcv  # MC_COMMISSION_V2\nfrom . import mc_late as mcl  # MC_LATE_V1\n'),
  ('core/urls.py', 'routes', "    path('director/mc-commission/', mcv.mc_commission_review, name='mc_commission_review'),  # MC_COMMISSION_V2\n", "    path('director/mc-commission/', mcv.mc_commission_review, name='mc_commission_review'),  # MC_COMMISSION_V2\n    path('multichoice/missed/', mcl.mc_late_staff, name='mc_late_staff'),  # MC_LATE_V1\n    path('director/mc-late/', mcl.mc_late_review, name='mc_late_review'),  # MC_LATE_V1\n    path('director/mc-late/<int:pk>/decide/', mcl.mc_late_decide, name='mc_late_decide'),  # MC_LATE_V1\n    path('director/mc-late/add/', mcl.mc_late_direct, name='mc_late_direct'),  # MC_LATE_V1\n"),
  ('templates/multichoice_dashboard.html', 'link to the form', '<div id="tab-record" class="tab-panel active">\n', '<div id="tab-record" class="tab-panel active">\n  <p style="text-align:right;margin:0 0 .6rem;font-size:.82rem;">{# MC_LATE_V1 #}<a href="{% url \'mc_late_staff\' %}">🕘 Forgot to record an earlier sale? →</a></p>\n'),
  ('templates/director/mc_commission.html', 'link to missed sales', '<h1 class="mk-t">💳 MultiChoice Commission</h1>\n', '<h1 class="mk-t">💳 MultiChoice Commission</h1>\n<p class="mk-s"><a href="{% url \'mc_late_review\' %}">🕘 Missed sales (back-dated entries) →</a></p>{# MC_LATE_V1 #}\n'),
]

if not os.path.exists(p("core", "mc_commission_views.py")):
    sys.exit("Run this from the project root (core/mc_commission_views.py not found). Nothing changed.")

# phase 1: check every anchor
todo = []
for rel, label, old, new in PATCHES:
    s = open(p(*rel.split("/")), encoding="utf-8", newline="").read()
    if old == "__APPEND__":
        if "class MultiChoiceLateSale" not in s:
            todo.append((rel, label, old, new))
        continue
    if new in s:
        continue
    if s.count(old) != 1:
        sys.exit("Anchor '%s' in %s found %d times (expected 1). Nothing was changed." % (label, rel, s.count(old)))
    todo.append((rel, label, old, new))

# migration number
mdir = p("core", "migrations")
existing = [f for f in os.listdir(mdir) if f[:4].isdigit() and f.endswith(".py")]
have = [f for f in existing if f.endswith("_mc_late_sales.py")]
if have:
    migfile = None
else:
    last = sorted(existing)[-1]
    num = int(last[:4]) + 1
    migfile = "%04d_mc_late_sales.py" % num
    dep = last[:-3]

# phase 2: write
for rel, content in NEWFILES.items():
    fp = p(*rel.split("/"))
    os.makedirs(os.path.dirname(fp), exist_ok=True)
    if not os.path.exists(fp) or open(fp, encoding="utf-8").read() != content:
        open(fp, "w", encoding="utf-8").write(content); print("wrote", rel)
for rel, label, old, new in todo:
    fp = p(*rel.split("/"))
    if not os.path.exists(fp + ".bak"):
        shutil.copy(fp, fp + ".bak")
    s = open(fp, encoding="utf-8", newline="").read()
    if old == "__APPEND__":
        s = s.rstrip("\n") + "\n" + MODEL
    else:
        s = s.replace(old, new, 1)
    open(fp, "w", encoding="utf-8", newline="").write(s); print("patched", rel, "-", label)
if migfile:
    open(os.path.join(mdir, migfile), "w", encoding="utf-8").write(MIGRATION.replace("__DEP__", dep))
    print("wrote migration", migfile, "(depends on %s)" % dep)
print("Done. Now run: python manage.py migrate   then commit and push.")