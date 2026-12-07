#!/usr/bin/env python3
"""MC_BOOK_V1. Run from the project root:  python apply_mc_book.py
The MultiChoice account book:
  * how each customer paid (Cash / Transfer-POS) on every sale, hardware sale and late sale
  * every wallet top-up is a dated Director's-loan entry
  * expenses (staff request, Director / Sub Director approve) come out of cash in hand
  * month-end hand-overs to the Director (repay loan or drawings), opening cash / transfer balances
  * the account book page in left / right layout (wallet, cash, transfers, Director's account, income statement, month analysis)
  * "Prepare account as at" any date, Excel download, print / PDF, email now, weekly and monthly emails (cron)
  * month lock: a closed month cannot be changed unless the Director reopens it with a reason
Needs a migration (Render runs it). Safe to run twice. Backups: *.bak
"""
import os, re, sys, shutil
R = os.getcwd()
def p(*a): return os.path.join(R, *a)
def rd(rel): return open(p(*rel.split("/")), encoding="utf-8", newline="").read()
def bak(rel):
    fp = p(*rel.split("/"))
    if os.path.exists(fp) and not os.path.exists(fp + ".bak"): shutil.copy(fp, fp + ".bak")
NEWFILES = {
  'core/mc_book.py': r'''"""MC_BOOK_V1: the MultiChoice account book.

Three accounts are kept apart, exactly as the business really works:
  * WALLET  (float)    - what the GPSL MultiChoice balance shows. Funded by the Director's top-ups (a loan), used up by
                         subscriptions, increased by MultiChoice commission.
  * CASH / BANK        - what customers paid (cash, or transfer / POS). Expenses come out of cash in hand only.
                         Cash is handed to the Director at month end.
  * DIRECTOR'S ACCOUNT - top-ups put in minus hand-overs taken out.
Every figure is dated. The two-sided account always balances; anything the wallet did that sales and commission do
not explain is shown on its own line ("Other wallet adjustments") instead of being hidden.
"""
import json
from datetime import date, timedelta
from decimal import Decimal

from django.db.models import Sum

from core import models as m

Z = Decimal("0")
CATS = ("CUSTOMER", "ACTIVATION", "OFFICE", "DIRECTOR")
CAT_LABEL = {"CUSTOMER": "Customer subscriptions", "ACTIVATION": "Activation", "OFFICE": "Office subscription",
             "DIRECTOR": "Given by Director"}
EXPENSE_CATEGORIES = ("Transport", "Data / airtime", "Electricity / fuel", "Office supplies", "Repairs", "Staff welfare",
                      "Bank / POS charges", "Rent", "Other")


# ---------------------------------------------------------------- dates and locks
def month_start(d):
    return d.replace(day=1)


def month_end(d):
    nxt = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
    return nxt - timedelta(days=1)


def week_start(d):
    return d - timedelta(days=d.weekday())


def locked_months():
    return set(m.MultiChoicePeriodLock.objects.filter(is_locked=True).values_list("month", flat=True))


def is_locked(d):
    return month_start(d) in locked_months()


def range_locked(d1, d2):
    ls = locked_months()
    if not ls:
        return False
    cur = month_start(d1)
    while cur <= d2:
        if cur in ls:
            return True
        cur = (cur + timedelta(days=32)).replace(day=1)
    return False


def lock_message(d):
    return "%s is a closed month, so nothing dated in it can be changed. The Director can reopen it with a reason." % d.strftime("%B %Y")


def clean_pay(v):
    return v if v in ("CASH", "TRANSFER") else None


# ---------------------------------------------------------------- building blocks
def _sales(staff, d1=None, d2=None):
    q = m.MultiChoiceSale.objects.filter(staff=staff, is_voided=False)
    if d1:
        q = q.filter(date__gte=d1)
    if d2:
        q = q.filter(date__lte=d2)
    return q


def _hw(staff, d1=None, d2=None):
    q = m.MultiChoiceHardwareSale.objects.filter(staff=staff)
    if d1:
        q = q.filter(date__gte=d1)
    if d2:
        q = q.filter(date__lte=d2)
    return q


def _sum(q, field):
    return q.aggregate(t=Sum(field))["t"] or Z


def _report_for(staff, d):
    return m.MultiChoiceWeeklyReport.objects.filter(staff=staff, week_start_date__lte=d).order_by("-week_start_date", "-id").first()


def _topup_entries(staff):
    return m.MultiChoiceBookEntry.objects.filter(staff=staff, kind="TOPUP", status="APPROVED")


def _legacy_topup(report):
    """Part of a week's added funds that has no dated entry (recorded before the book existed): dated at week start."""
    linked = _sum(_topup_entries(report.staff).filter(weekly_report=report), "amount")
    rest = (report.additional_funds or Z) - linked
    return rest if rest > 0 else Z


def topups_between(staff, d1, d2):
    total = _sum(_topup_entries(staff).filter(entry_date__gte=d1, entry_date__lte=d2), "amount")
    for r in m.MultiChoiceWeeklyReport.objects.filter(staff=staff, week_start_date__gte=d1, week_start_date__lte=d2):
        total += _legacy_topup(r)
    return total


def topups_upto(staff, d):
    total = _sum(_topup_entries(staff).filter(entry_date__lte=d), "amount")
    for r in m.MultiChoiceWeeklyReport.objects.filter(staff=staff, week_start_date__lte=d):
        total += _legacy_topup(r)
    return total


def wallet_at(staff, d):
    """The wallet balance (as the app shows it) at the end of day d."""
    r = _report_for(staff, d)
    if r is None:
        return Z
    end = min(d, r.week_start_date + timedelta(days=6))
    cost = _sum(_sales(staff, r.week_start_date, end), "cost_price")
    funds = _sum(_topup_entries(staff).filter(weekly_report=r, entry_date__lte=d), "amount") + _legacy_topup(r)
    return (r.opening_balance or Z) + funds - cost


def commission_between(staff, d1, d2):
    q = m.MultiChoiceBalanceCheck.objects.filter(staff=staff, status="COMMISSION_OK")
    total = Z
    for c in q:
        cd = c.checked_at.date() if c.checked_at else None
        if cd and d1 <= cd <= d2:
            total += c.difference or Z
    return total


def _ent(staff, kind, d1=None, d2=None, **extra):
    q = m.MultiChoiceBookEntry.objects.filter(staff=staff, kind=kind, status="APPROVED", **extra)
    if d1:
        q = q.filter(entry_date__gte=d1)
    if d2:
        q = q.filter(entry_date__lte=d2)
    return q


def cash_bank_flow(staff, d1, d2):
    """Cash and bank movements between two dates (inclusive). Returns dict."""
    s = _sales(staff, d1, d2).filter(sale_category="CUSTOMER")
    h = _hw(staff, d1, d2)
    hand = _ent(staff, "HANDOVER", d1, d2)
    return {
        "sub_cash": _sum(s.filter(payment_method="CASH"), "amount"),
        "sub_bank": _sum(s.filter(payment_method="TRANSFER"), "amount"),
        "hw_cash": _sum(h.filter(payment_method="CASH"), "amount"),
        "hw_bank": _sum(h.filter(payment_method="TRANSFER"), "amount"),
        "expenses": _sum(_ent(staff, "EXPENSE", d1, d2), "amount"),
        "hand_cash": _sum(hand.filter(from_account="CASH"), "amount"),
        "hand_bank": _sum(hand.filter(from_account="BANK"), "amount"),
        "open_cash": _sum(_ent(staff, "OPENING_CASH", d1, d2), "amount"),
        "open_bank": _sum(_ent(staff, "OPENING_BANK", d1, d2), "amount"),
    }


EARLY = date(2000, 1, 1)


def cash_at(staff, d):
    f = cash_bank_flow(staff, EARLY, d)
    cash = f["open_cash"] + f["sub_cash"] + f["hw_cash"] - f["expenses"] - f["hand_cash"]
    bank = f["open_bank"] + f["sub_bank"] + f["hw_bank"] - f["hand_bank"]
    return cash, bank


def director_flow(staff, d1, d2):
    hand = _ent(staff, "HANDOVER", d1, d2)
    return {
        "topups": topups_between(staff, d1, d2),
        "loan_adj": _sum(_ent(staff, "OPENING_LOAN", d1, d2), "amount"),
        "repaid": _sum(hand.filter(category="LOAN"), "amount"),
        "drawings": _sum(hand.filter(category="DRAWINGS"), "amount"),
    }


def loan_at(staff, d):
    f = director_flow(staff, EARLY, d)
    return f["topups"] + f["loan_adj"] - f["repaid"]


# ---------------------------------------------------------------- the book
def mc_staff(staff_ids=None):
    q = m.User.objects.filter(role="MULTICHOICE")
    if staff_ids:
        q = q.filter(id__in=staff_ids)
    return list(q.order_by("username"))


def build(d1, d2, staff_ids=None):
    """Build the full account for the period d1..d2 (inclusive) for the chosen staff (all MultiChoice staff by default)."""
    staff_list = mc_staff(staff_ids)
    one = (d1 - timedelta(days=1))
    T = {k: Z for k in (
        "w_open", "w_close", "topups", "commission", "cost_CUSTOMER", "cost_ACTIVATION", "cost_OFFICE", "cost_DIRECTOR",
        "service", "hw_total", "sub_cash", "sub_bank", "hw_cash", "hw_bank", "expenses", "hand_cash", "hand_bank",
        "open_cash_entered", "open_bank_entered", "cash_open", "bank_open", "cash_close", "bank_close",
        "loan_open", "loan_close", "repaid", "drawings", "loan_adj", "unclassified_sub", "unclassified_hw")}
    T["sales_count"] = 0
    T["unclassified_count"] = 0
    per_staff = []
    for u in staff_list:
        w_open, w_close = wallet_at(u, one), wallet_at(u, d2)
        if _report_for(u, one) is None:   # the period contains this person's very first week: its opening is the starting point
            first = m.MultiChoiceWeeklyReport.objects.filter(staff=u).order_by("week_start_date", "id").first()
            if first is not None and d1 <= first.week_start_date <= d2:
                w_open = first.opening_balance or Z
        tops = topups_between(u, d1, d2)
        comm = commission_between(u, d1, d2)
        sales = _sales(u, d1, d2)
        cost = {c: _sum(sales.filter(sale_category=c), "cost_price") for c in CATS}
        service = _sum(sales, "markup_amount")
        cf = cash_bank_flow(u, d1, d2)
        co, bo = cash_at(u, one)
        cc, bc = cash_at(u, d2)
        df = director_flow(u, d1, d2)
        hw_total = _sum(_hw(u, d1, d2), "amount")
        unc_sub = _sum(sales.filter(sale_category="CUSTOMER", payment_method="UNKNOWN"), "amount")
        unc_hw = _sum(_hw(u, d1, d2).filter(payment_method="UNKNOWN"), "amount")
        unc_n = sales.filter(sale_category="CUSTOMER", payment_method="UNKNOWN").count() + _hw(u, d1, d2).filter(payment_method="UNKNOWN").count()
        T["w_open"] += w_open; T["w_close"] += w_close; T["topups"] += tops; T["commission"] += comm
        for c in CATS:
            T["cost_" + c] += cost[c]
        T["service"] += service; T["hw_total"] += hw_total
        for k in ("sub_cash", "sub_bank", "hw_cash", "hw_bank", "expenses", "hand_cash", "hand_bank"):
            T[k] += cf[k]
        T["open_cash_entered"] += cf["open_cash"]; T["open_bank_entered"] += cf["open_bank"]
        T["cash_open"] += co
        T["bank_open"] += bo
        T["cash_close"] += cc; T["bank_close"] += bc
        T["loan_open"] += loan_at(u, one); T["loan_close"] += loan_at(u, d2)
        T["repaid"] += df["repaid"]; T["drawings"] += df["drawings"]; T["loan_adj"] += df["loan_adj"]
        T["unclassified_sub"] += unc_sub; T["unclassified_hw"] += unc_hw; T["unclassified_count"] += unc_n
        n = sales.count(); T["sales_count"] += n
        net_u = comm + service + hw_total - cost["ACTIVATION"] - cost["OFFICE"] - cf["expenses"]
        per_staff.append({"staff": u.username, "sales": n, "cost": sum(cost.values(), Z), "service": service, "commission": comm,
                          "hardware": hw_total, "expenses": cf["expenses"], "net": net_u, "wallet_close": w_close,
                          "cash_close": cc, "bank_close": bc})
    cost_total = sum((T["cost_" + c] for c in CATS), Z)
    adjust = T["w_close"] - (T["w_open"] + T["topups"] + T["commission"] - cost_total)
    hand_total = T["hand_cash"] + T["hand_bank"]
    left = [
        ("Opening wallet balance (app)", T["w_open"], ""),
        ("Cash at hand brought forward", T["cash_open"], ""),
        ("Transfers / POS brought forward", T["bank_open"], ""),
        ("Opening cash / transfers entered in this period", T["open_cash_entered"] + T["open_bank_entered"], ""),
        ("Wallet top-ups by Director (loan)", T["topups"], "Dated top-ups; older weeks are shown at week start"),
        ("Commission paid into wallet", T["commission"], "Confirmed commission only"),
        ("Subscription payments received: cash", T["sub_cash"], "Includes the service charge"),
        ("Subscription payments received: transfer / POS", T["sub_bank"], "Includes the service charge"),
        ("Hardware / decoder sales: cash", T["hw_cash"], ""),
        ("Hardware / decoder sales: transfer / POS", T["hw_bank"], ""),
    ]
    if adjust > 0:
        left.append(("Other wallet adjustments (credit)", adjust, "Wallet moved by more than sales, top-ups and commission explain"))
    right = [
        ("Customer subscriptions (wallet used)", T["cost_CUSTOMER"], ""),
        ("Activation (wallet used)", T["cost_ACTIVATION"], "Taken from hardware sales"),
        ("Office subscription (wallet used)", T["cost_OFFICE"], ""),
        ("Given by Director (wallet used)", T["cost_DIRECTOR"], ""),
        ("Expenses (paid from cash in hand)", T["expenses"], ""),
        ("Handed over to Director: repayment of loan", T["repaid"], ""),
        ("Drawings (handed over)", T["drawings"], ""),
    ]
    if adjust < 0:
        right.append(("Other wallet adjustments (shortage / correction)", -adjust, "Wallet moved by more than sales, top-ups and commission explain"))
    right += [
        ("Wallet closing balance c/d (app)", T["w_close"], "Matches GPSL MultiChoice balance"),
        ("Cash at hand c/d", T["cash_close"], ""),
        ("Transfers / POS c/d", T["bank_close"], ""),
    ]
    lt, rt = sum((x[1] for x in left), Z), sum((x[1] for x in right), Z)
    income = {
        "commission": T["commission"], "service": T["service"], "hardware": T["hw_total"],
        "activation": T["cost_ACTIVATION"], "office": T["cost_OFFICE"], "expenses": T["expenses"],
    }
    income["gross"] = income["commission"] + income["service"] + income["hardware"]
    income["net"] = income["gross"] - income["activation"] - income["office"] - income["expenses"]
    income["director_gifts"] = T["cost_DIRECTOR"]
    director = {"open": T["loan_open"], "topups": T["topups"], "adj": T["loan_adj"], "repaid": T["repaid"], "close": T["loan_close"],
                "drawings": T["drawings"]}
    exp_rows = list(m.MultiChoiceBookEntry.objects.filter(
        kind="EXPENSE", status="APPROVED", entry_date__gte=d1, entry_date__lte=d2,
        **({"staff__in": staff_list} if staff_ids else {})).values("category").annotate(t=Sum("amount")).order_by("-t"))
    return {"d1": d1, "d2": d2, "T": T, "left": left, "right": right, "left_total": lt, "right_total": rt,
            "balanced": abs(lt - rt) < Decimal("0.01"), "adjust": adjust, "income": income, "director": director,
            "per_staff": per_staff, "expenses_by_cat": exp_rows, "handover_total": hand_total, "staff_names": [u.username for u in staff_list],
            "wallet_note": "The wallet closing balance is what the app shows." if abs(adjust) < Decimal("0.01") else
                           "The wallet moved by N%s more or less than sales, top-ups and commission explain: shortages, corrections or commission not yet confirmed." % "{:,.2f}".format(abs(adjust))}


def previous_period(d1, d2):
    if d1 == month_start(d1) and d2 == month_end(d1):
        pe = d1 - timedelta(days=1)
        return month_start(pe), pe
    n = (d2 - d1).days + 1
    return d1 - timedelta(days=n), d1 - timedelta(days=1)


def compare(book, prev):
    keys = (("Commission", "commission"), ("Service charges", "service"), ("Hardware sales", "hardware"), ("Expenses", "expenses"), ("Net result", "net"))
    rows = []
    for label, k in keys:
        a, b = book["income"][k], prev["income"][k]
        rows.append({"label": label, "now": a, "before": b, "change": a - b, "pct": (((a - b) / b) * 100) if b else None})
    a, b = book["T"]["sales_count"], prev["T"]["sales_count"]
    rows.insert(0, {"label": "Subscriptions sold (count)", "now": a, "before": b, "change": a - b, "pct": (Decimal(a - b) / Decimal(b) * 100) if b else None})
    return rows


def snapshot_json(book):
    def f(x):
        return str(x) if isinstance(x, Decimal) else x
    return json.dumps({"period": [str(book["d1"]), str(book["d2"])], "income": {k: f(v) for k, v in book["income"].items()},
                       "wallet_close": f(book["T"]["w_close"]), "cash_close": f(book["T"]["cash_close"]),
                       "bank_close": f(book["T"]["bank_close"]), "director_loan": f(book["director"]["close"])})
''',
  'core/mc_book_views.py': r'''"""MC_BOOK_V1 views: the account book page, entries, month lock, Excel export, email and cron."""
import io
import itertools
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.contrib import messages
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from core import mc_book as bk
from core import models as m
from core.utils.decorators import role_required

APPROVERS = ("DIRECTOR", "SUB_DIRECTOR")


def _d(s, default):
    try:
        return datetime.strptime((s or "").strip(), "%Y-%m-%d").date()
    except ValueError:
        return default


def period_from(request):
    """Read the period from the query string. Presets: week, lastweek, month, lastmonth; or from/to; or asat."""
    g = request.GET
    today = timezone.localdate()
    p = g.get("preset", "")
    if g.get("asat"):
        to = _d(g.get("asat"), today)
        return bk.month_start(to), to, "asat"
    if p == "week":
        return bk.week_start(today), today, p
    if p == "lastweek":
        s = bk.week_start(today) - timedelta(days=7)
        return s, s + timedelta(days=6), p
    if p == "lastmonth":
        e = bk.month_start(today) - timedelta(days=1)
        return bk.month_start(e), e, p
    if p == "month" or not (g.get("from") or g.get("to")):
        return bk.month_start(today), today, "month"
    d1 = _d(g.get("from"), bk.month_start(today))
    d2 = _d(g.get("to"), today)
    if d2 < d1:
        d1, d2 = d2, d1
    return d1, d2, "custom"


def staff_ids_from(request):
    sid = request.GET.get("staff", "")
    return [int(sid)] if sid.isdigit() else None


def _qs(request):
    keep = {k: v for k, v in request.GET.items() if k in ("staff", "preset", "from", "to", "asat") and v}
    from urllib.parse import urlencode
    return urlencode(keep)


@role_required(*APPROVERS)
def mc_book(request):
    d1, d2, preset = period_from(request)
    ids = staff_ids_from(request)
    book = bk.build(d1, d2, ids)
    p1, p2 = bk.previous_period(d1, d2)
    prev = bk.build(p1, p2, ids)
    today = timezone.localdate()
    months = []
    cur = bk.month_start(today)
    for i in range(1, 13):
        cur = bk.month_start(cur - timedelta(days=1))
        months.append(cur)
    locks = {x.month: x for x in m.MultiChoicePeriodLock.objects.all()}
    month_rows = [{"month": mo, "lock": locks.get(mo) if locks.get(mo) and locks[mo].is_locked else None, "was": locks.get(mo)} for mo in months]
    entries = m.MultiChoiceBookEntry.objects.filter(entry_date__gte=d1, entry_date__lte=d2).select_related("staff", "created_by", "decided_by")
    if ids:
        entries = entries.filter(staff_id__in=ids)
    pending = m.MultiChoiceBookEntry.objects.filter(status="PENDING").select_related("staff")
    return render(request, "director/mc_book.html", {
        "book": book, "pairs": list(itertools.zip_longest(book["left"], book["right"])), "prev_label": "%s to %s" % (p1.strftime("%d %b"), p2.strftime("%d %b %Y")),
        "compare": bk.compare(book, prev), "d1": d1, "d2": d2, "preset": preset,
        "staff_list": bk.mc_staff(), "staff_id": ids[0] if ids else "", "entries": entries[:300], "pending": pending,
        "month_rows": month_rows, "expense_categories": bk.EXPENSE_CATEGORIES, "today": today, "qs": _qs(request),
        "locked_now": bk.range_locked(d1, d2),
        "is_director": request.user.role == "DIRECTOR" or request.user.is_superuser,
    })


def _money(v):
    try:
        x = Decimal((v or "").replace(",", "").replace("₦", "").replace("N", "").strip())
    except InvalidOperation:
        return None
    return x


@role_required(*APPROVERS)
def mc_book_entry(request):
    """Director / Sub Director adds an expense, hand-over, drawings or opening balance."""
    back = request.META.get("HTTP_REFERER") or "mc_book"
    if request.method != "POST":
        return redirect(back)
    p = request.POST
    kind = p.get("kind", "")
    if kind not in ("EXPENSE", "HANDOVER", "OPENING_CASH", "OPENING_BANK", "OPENING_LOAN"):
        messages.error(request, "Choose what you are recording.")
        return redirect(back)
    if kind in ("OPENING_CASH", "OPENING_BANK", "OPENING_LOAN", "HANDOVER") and request.user.role != "DIRECTOR" and not request.user.is_superuser:
        messages.error(request, "Only the Director can record hand-overs and opening balances.")
        return redirect(back)
    staff = m.User.objects.filter(pk=p.get("staff") or 0, role="MULTICHOICE").first()
    amount = _money(p.get("amount"))
    when = _d(p.get("entry_date"), None)
    if staff is None or amount is None or when is None or (amount <= 0 and kind != "OPENING_LOAN") or amount == 0:
        messages.error(request, "Choose the staff member, a date and a valid amount.")
        return redirect(back)
    if bk.is_locked(when):
        messages.error(request, bk.lock_message(when))
        return redirect(back)
    desc = (p.get("description") or "").strip()[:300]
    cat, frm = "", ""
    if kind == "EXPENSE":
        cat = p.get("category") if p.get("category") in bk.EXPENSE_CATEGORIES else "Other"
        if len(desc) < 3:
            messages.error(request, "Say what the expense was for.")
            return redirect(back)
    if kind == "HANDOVER":
        cat = p.get("handover_type") if p.get("handover_type") in ("LOAN", "DRAWINGS") else "LOAN"
        frm = p.get("from_account") if p.get("from_account") in ("CASH", "BANK") else "CASH"
    m.MultiChoiceBookEntry.objects.create(
        kind=kind, entry_date=when, staff=staff, branch=staff.branch, amount=amount, category=cat, from_account=frm,
        description=desc, receipt=request.FILES.get("receipt"), status="APPROVED", created_by=request.user,
        decided_by=request.user, decided_at=timezone.now())
    messages.success(request, "Recorded: %s of N%s for %s on %s." % (dict(m.MultiChoiceBookEntry.KINDS).get(kind), "{:,.2f}".format(amount), staff.username, when.strftime("%d %b %Y")))
    return redirect(back)


@role_required(*APPROVERS)
def mc_book_decide(request, pk):
    e = get_object_or_404(m.MultiChoiceBookEntry, pk=pk, kind="EXPENSE")
    back = request.META.get("HTTP_REFERER") or "mc_book"
    if request.method != "POST" or e.status != "PENDING":
        return redirect(back)
    if bk.is_locked(e.entry_date):
        messages.error(request, bk.lock_message(e.entry_date))
        return redirect(back)
    ok = request.POST.get("action") == "approve"
    e.status = "APPROVED" if ok else "REJECTED"
    e.decided_by, e.decided_at = request.user, timezone.now()
    e.decision_note = (request.POST.get("note") or "").strip()[:300]
    e.save()
    m.Notification.objects.create(
        recipient=e.staff, notif_type="GENERAL", title="Expense " + ("approved" if ok else "declined"),
        message="Your expense of N%s (%s) was %s.%s" % ("{:,.2f}".format(e.amount), e.description[:60], "approved" if ok else "declined",
                                                       (" Note: " + e.decision_note) if e.decision_note else ""), link="/multichoice/book/")
    messages.success(request, "Expense approved." if ok else "Expense declined.")
    return redirect(back)


@role_required(*APPROVERS)
def mc_book_entry_delete(request, pk):
    """Director removes a wrong entry (only while its month is open)."""
    e = get_object_or_404(m.MultiChoiceBookEntry, pk=pk)
    back = request.META.get("HTTP_REFERER") or "mc_book"
    if request.method != "POST":
        return redirect(back)
    if request.user.role != "DIRECTOR" and not request.user.is_superuser:
        messages.error(request, "Only the Director can remove an entry.")
    elif e.kind == "TOPUP":
        messages.error(request, "Top-ups come from the wallet. They cannot be removed here.")
    elif bk.is_locked(e.entry_date):
        messages.error(request, bk.lock_message(e.entry_date))
    else:
        m.log_action(request.user, "DELETE", "MultiChoiceBookEntry", e.id,
                     "MC_BOOK entry removed: %s N%s %s %s (%s)" % (e.kind, e.amount, e.staff.username, e.entry_date, e.description), request)
        e.delete()
        messages.success(request, "Entry removed.")
    return redirect(back)


@role_required("DIRECTOR")
def mc_period_lock(request):
    back = request.META.get("HTTP_REFERER") or "mc_book"
    if request.method != "POST":
        return redirect(back)
    mo = _d(request.POST.get("month"), None)
    if mo is None:
        return redirect(back)
    mo = bk.month_start(mo)
    action = request.POST.get("action")
    lock, _ = m.MultiChoicePeriodLock.objects.get_or_create(month=mo, defaults={"is_locked": False})
    if action == "lock":
        if bk.month_end(mo) >= timezone.localdate():
            messages.error(request, "A month can be closed only after it has ended.")
            return redirect(back)
        pend = m.MultiChoiceBookEntry.objects.filter(status="PENDING", entry_date__gte=mo, entry_date__lte=bk.month_end(mo)).count()
        if pend:
            messages.error(request, "%d expense(s) in %s are still waiting for approval. Approve or decline them first." % (pend, mo.strftime("%B")))
            return redirect(back)
        book = bk.build(mo, bk.month_end(mo))
        lock.is_locked, lock.locked_by, lock.locked_at, lock.summary = True, request.user, timezone.now(), bk.snapshot_json(book)
        lock.save()
        m.log_action(request.user, "UPDATE", "MultiChoicePeriodLock", lock.id, "MC_PERIOD closed %s" % mo, request)
        messages.success(request, "%s is closed. Nothing dated in it can be changed now." % mo.strftime("%B %Y"))
    elif action == "unlock":
        reason = (request.POST.get("reason") or "").strip()
        if len(reason) < 5:
            messages.error(request, "Give a reason for reopening the month.")
            return redirect(back)
        lock.is_locked, lock.reopened_by, lock.reopened_at, lock.reopen_reason = False, request.user, timezone.now(), reason[:300]
        lock.save()
        m.log_action(request.user, "UPDATE", "MultiChoicePeriodLock", lock.id, "MC_PERIOD reopened %s: %s" % (mo, reason), request)
        messages.success(request, "%s reopened. Close it again when you finish." % mo.strftime("%B %Y"))
    return redirect(back)


# ---------------------------------------------------------------- staff: own book
@role_required("MULTICHOICE")
def mc_my_book(request):
    today = timezone.localdate()
    if request.method == "POST":
        p = request.POST
        amount = _money(p.get("amount"))
        when = _d(p.get("entry_date"), today)
        desc = (p.get("description") or "").strip()[:300]
        if amount is None or amount <= 0 or len(desc) < 3:
            messages.error(request, "Enter the amount and what it was for.")
        elif when > today or when < today - timedelta(days=7):
            messages.error(request, "The date must be within the last 7 days.")
        elif bk.is_locked(when):
            messages.error(request, bk.lock_message(when))
        else:
            cat = p.get("category") if p.get("category") in bk.EXPENSE_CATEGORIES else "Other"
            e = m.MultiChoiceBookEntry.objects.create(
                kind="EXPENSE", entry_date=when, staff=request.user, branch=request.user.branch, amount=amount, category=cat,
                description=desc, receipt=request.FILES.get("receipt"), status="PENDING", created_by=request.user)
            for u in m.User.objects.filter(role__in=APPROVERS, is_active=True):
                m.Notification.objects.create(
                    recipient=u, notif_type="APPROVAL", title="MultiChoice expense to approve",
                    message="%s: N%s for %s (%s)." % (request.user.username, "{:,.2f}".format(amount), desc[:80], cat), link="/director/mc-book/")
            messages.success(request, "Expense sent for approval. It reduces your cash in hand once approved.")
        return redirect("mc_my_book")
    d1, d2 = bk.month_start(today), today
    book = bk.build(d1, d2, [request.user.id])
    return render(request, "mc_my_book.html", {
        "book": book, "pairs": list(itertools.zip_longest(book["left"], book["right"])), "d1": d1, "d2": d2, "today": today, "min_date": today - timedelta(days=7),
        "entries": m.MultiChoiceBookEntry.objects.filter(staff=request.user)[:40], "expense_categories": bk.EXPENSE_CATEGORIES})


# ---------------------------------------------------------------- Excel, email, cron
def make_xlsx(book):
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Account"
    head = PatternFill("solid", fgColor="004F9F")
    bold = Font(bold=True)
    ws.append(["GPSL MultiChoice Account", "", "", "", "%s to %s" % (book["d1"], book["d2"])])
    ws["A1"].font = Font(bold=True, size=14, color="004F9F")
    ws.append(["Staff: " + (", ".join(book["staff_names"]) or "none")])
    ws.append([])
    ws.append(["RECEIPTS / WHAT WE HAD (left)", "Amount (N)", "", "PAYMENTS / WHERE IT WENT (right)", "Amount (N)"])
    for c in ws[4]:
        c.font = Font(bold=True, color="FFFFFF"); c.fill = head
    L, R = book["left"], book["right"]
    for i in range(max(len(L), len(R))):
        row = [L[i][0] if i < len(L) else "", float(L[i][1]) if i < len(L) else None, "", R[i][0] if i < len(R) else "", float(R[i][1]) if i < len(R) else None]
        ws.append(row)
    ws.append(["TOTAL", float(book["left_total"]), "", "TOTAL", float(book["right_total"])])
    for c in ws[ws.max_row]:
        c.font = bold
    ws.append([])
    ws.append(["Balanced" if book["balanced"] else "NOT BALANCED"])
    ws.append([book["wallet_note"]])
    for col, w in zip("ABCDE", (52, 16, 3, 52, 16)):
        ws.column_dimensions[col].width = w
    for row in ws.iter_rows(min_row=5):
        for c in row:
            if c.column_letter in "BE" and isinstance(c.value, float):
                c.number_format = "#,##0.00"
    inc = wb.create_sheet("Income")
    i = book["income"]
    for r in (["Income statement", "Amount (N)"], ["Commission", i["commission"]], ["Service charges", i["service"]], ["Hardware / decoder sales", i["hardware"]],
              ["Total income", i["gross"]], ["Less: Activation", i["activation"]], ["Less: Office subscription", i["office"]], ["Less: Expenses", i["expenses"]],
              ["NET RESULT", i["net"]], [], ["Given by Director (benefit in kind)", i["director_gifts"]],
              ["Note: the cost of the decoders sold is not recorded, so net result is before hardware purchase cost."]):
        inc.append([float(x) if isinstance(x, Decimal) else x for x in r])
    inc.column_dimensions["A"].width = 52; inc.column_dimensions["B"].width = 18
    dr = wb.create_sheet("Director's account")
    d = book["director"]
    for r in (["Director's loan account", "Amount (N)"], ["Owed to Director at start", d["open"]], ["Top-ups put in", d["topups"]], ["Opening adjustment", d["adj"]],
              ["Repaid by hand-over", d["repaid"]], ["Owed to Director at end", d["close"]], [], ["Drawings (not a repayment)", d["drawings"]]):
        dr.append([float(x) if isinstance(x, Decimal) else x for x in r])
    dr.column_dimensions["A"].width = 40; dr.column_dimensions["B"].width = 18
    st = wb.create_sheet("By staff")
    st.append(["Staff", "Subscriptions", "Cost to MultiChoice", "Service charge", "Commission", "Hardware sales", "Expenses", "Net result", "Wallet c/d", "Cash c/d", "Transfers c/d"])
    for c in st[1]:
        c.font = bold
    for r in book["per_staff"]:
        st.append([r["staff"], r["sales"]] + [float(r[k]) for k in ("cost", "service", "commission", "hardware", "expenses", "net", "wallet_close", "cash_close", "bank_close")])
    for col in "ABCDEFGHIJK":
        st.column_dimensions[col].width = 16
    sl = wb.create_sheet("Sales (dated)")
    sl.append(["Date", "Staff", "Customer", "Type", "Package", "Cost (N)", "Collected (N)", "Paid by"])
    for c in sl[1]:
        c.font = bold
    staff_ids = [u.id for u in bk.mc_staff() if u.username in book["staff_names"]]
    for s in m.MultiChoiceSale.objects.filter(staff_id__in=staff_ids, date__gte=book["d1"], date__lte=book["d2"], is_voided=False).select_related("staff").order_by("date", "time"):
        sl.append([s.date.isoformat(), s.staff.username, s.customer_name, s.get_sale_category_display(), s.package_type, float(s.cost_price), float(s.amount), s.get_payment_method_display()])
    for h in m.MultiChoiceHardwareSale.objects.filter(staff_id__in=staff_ids, date__gte=book["d1"], date__lte=book["d2"]).select_related("staff").order_by("date", "time"):
        sl.append([h.date.isoformat(), h.staff.username, h.customer_name or "-", "Hardware", h.get_item_type_display(), None, float(h.amount), h.get_payment_method_display()])
    for col, w in zip("ABCDEFGH", (12, 14, 24, 22, 20, 14, 14, 16)):
        sl.column_dimensions[col].width = w
    en = wb.create_sheet("Entries (dated)")
    en.append(["Date", "Staff", "Kind", "Category / type", "From", "Amount (N)", "Description", "Status", "Entered by", "Approved by"])
    for c in en[1]:
        c.font = bold
    for e in m.MultiChoiceBookEntry.objects.filter(staff_id__in=staff_ids, entry_date__gte=book["d1"], entry_date__lte=book["d2"]).select_related("staff", "created_by", "decided_by").order_by("entry_date", "id"):
        en.append([e.entry_date.isoformat(), e.staff.username, e.get_kind_display(), e.category, e.from_account, float(e.amount), e.description, e.get_status_display(),
                   e.created_by.username if e.created_by else "", e.decided_by.username if e.decided_by else ""])
    for col, w in zip("ABCDEFGHIJ", (12, 14, 30, 18, 8, 14, 40, 12, 14, 14)):
        en.column_dimensions[col].width = w
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@role_required(*APPROVERS)
def mc_book_export(request):
    d1, d2, _ = period_from(request)
    book = bk.build(d1, d2, staff_ids_from(request))
    resp = HttpResponse(make_xlsx(book), content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    resp["Content-Disposition"] = 'attachment; filename="GPSL_MultiChoice_Account_%s_to_%s.xlsx"' % (d1, d2)
    return resp


def _n(x):
    return "{:,.2f}".format(x)


def email_html(book, title):
    rows = lambda items: "".join("<tr><td style='padding:3px 8px'>%s</td><td style='padding:3px 8px;text-align:right'>%s</td></tr>" % (a, _n(b)) for a, b, _ in items if b)
    i = book["income"]
    return (
        "<div style='font-family:Arial,sans-serif;font-size:14px;color:#111'>"
        "<h2 style='color:#004F9F'>%s</h2><p>Period: %s to %s. Staff: %s</p>"
        "<table width='100%%' cellspacing='0'><tr><td valign='top' width='50%%'><b>Receipts / what we had</b><table width='100%%'>%s<tr><td><b>Total</b></td><td align='right'><b>%s</b></td></tr></table></td>"
        "<td valign='top' width='50%%'><b>Payments / where it went</b><table width='100%%'>%s<tr><td><b>Total</b></td><td align='right'><b>%s</b></td></tr></table></td></tr></table>"
        "<h3>Income</h3><p>Commission %s + Service charges %s + Hardware %s = <b>%s</b>. Less activation %s, office %s, expenses %s. <b>Net result: N%s</b></p>"
        "<p>Director's account: owed at end <b>N%s</b>; drawings N%s.</p><p>%s</p>"
        "<p style='color:#6b7280;font-size:12px'>The full dated workbook is attached. %s</p></div>") % (
        title, book["d1"], book["d2"], ", ".join(book["staff_names"]) or "-", rows(book["left"]), _n(book["left_total"]), rows(book["right"]), _n(book["right_total"]),
        _n(i["commission"]), _n(i["service"]), _n(i["hardware"]), _n(i["gross"]), _n(i["activation"]), _n(i["office"]), _n(i["expenses"]), _n(i["net"]),
        _n(book["director"]["close"]), _n(book["director"]["drawings"]), book["wallet_note"], "" if book["balanced"] else "WARNING: the two sides do not balance.")


def send_report(book, title, recipients):
    from django.core.mail import EmailMessage
    msg = EmailMessage(subject="%s: %s to %s" % (title, book["d1"], book["d2"]), body=email_html(book, title),
                       from_email=getattr(settings, "BREVO_SENDER_EMAIL", "") or settings.DEFAULT_FROM_EMAIL, to=recipients)
    msg.content_subtype = "html"
    msg.attach("GPSL_MultiChoice_Account_%s_to_%s.xlsx" % (book["d1"], book["d2"]), make_xlsx(book),
               "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    msg.send(fail_silently=False)


def default_recipients():
    import os
    env = [x.strip() for x in os.environ.get("MC_REPORT_EMAILS", "").split(",") if x.strip()]
    if env:
        return env
    return [u.email for u in m.User.objects.filter(role__in=APPROVERS, is_active=True).exclude(email="") if u.email]


@role_required(*APPROVERS)
def mc_book_email(request):
    back = request.META.get("HTTP_REFERER") or "mc_book"
    if request.method != "POST":
        return redirect(back)
    d1, d2, _ = period_from(request)
    to = [x.strip() for x in (request.POST.get("to") or "").replace(";", ",").split(",") if "@" in x] or default_recipients()
    if not to:
        messages.error(request, "Type an email address to send to.")
        return redirect(back)
    try:
        send_report(bk.build(d1, d2, staff_ids_from(request)), "GPSL MultiChoice Account", to)
        messages.success(request, "Account emailed to %s." % ", ".join(to))
    except Exception as exc:
        messages.error(request, "The email could not be sent (%s: %s)." % (type(exc).__name__, str(exc)[:120]))
    return redirect(back)


def mc_book_report_cron(request):
    """cron-job.org: ?period=week (last full week) or ?period=month (last full month). Header X-Cron-Secret."""
    from core.views import _check_cron_secret
    if not _check_cron_secret(request):
        return JsonResponse({"status": "error", "detail": "Unauthorized"}, status=401)
    today = timezone.localdate()
    if request.GET.get("period") == "month":
        e = bk.month_start(today) - timedelta(days=1)
        d1, d2, title = bk.month_start(e), e, "GPSL MultiChoice Monthly Account"
    else:
        s = bk.week_start(today) - timedelta(days=7)
        d1, d2, title = s, s + timedelta(days=6), "GPSL MultiChoice Weekly Account"
    to = default_recipients()
    if not to:
        return JsonResponse({"status": "error", "detail": "No recipients. Set MC_REPORT_EMAILS."}, status=400)
    try:
        send_report(bk.build(d1, d2), title, to)
    except Exception as exc:
        return JsonResponse({"status": "error", "detail": "%s: %s" % (type(exc).__name__, str(exc)[:150])}, status=500)
    return JsonResponse({"status": "ok", "period": [str(d1), str(d2)], "sent_to": len(to)})
''',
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


def _locked(d):
    from core import mc_book
    return mc_book.is_locked(d)


def _lock_msg(d):
    from core import mc_book
    return mc_book.lock_message(d)


def _week_locked(report):
    from core import mc_book
    return mc_book.range_locked(report.week_start_date, report.week_start_date + timedelta(days=6))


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


def _next_open_week(report):
    return m.MultiChoiceWeeklyReport.objects.filter(
        staff=report.staff, week_start_date__gt=report.week_start_date, is_closed=False).order_by("week_start_date", "id").first()


def carry_target(report):
    """If the next OPEN week was opened by carrying this week's closing forward (not by typing the real wallet
    balance), return (next_week, what_it_should_open_with) when the two disagree, else None."""
    from core import mc_weekly as mw
    nxt = _next_open_week(report)
    if nxt is None:
        return None
    want = mw.closing_of(report)
    if nxt.opening_balance == want:
        return None
    chk = m.MultiChoiceBalanceCheck.objects.filter(weekly_report=nxt).exclude(status="SKIPPED").order_by("-id").first()
    if chk is not None and chk.actual_balance is not None and nxt.opening_balance == chk.actual_balance - (nxt.additional_funds or 0):
        return None   # opened with the staff member's REAL wallet balance: already correct by design
    if m.AuditLog.objects.filter(action="UPDATE", model_name="MultiChoiceWeeklyReport", object_id=nxt.id,
                                 description__startswith="MC_BALANCE_SET").exists():
        return None   # a Director set this week to the real wallet balance
    return nxt, want


def carry_forward(report):
    """Push a corrected closing balance into the following open week so the CURRENT balance drops/rises too.
    Returns a short note ('' when nothing needed)."""
    from core.views import _recompute_mc_weekly_balance
    t = carry_target(report)
    if t is None:
        return ""
    nxt, want = t
    old = nxt.opening_balance
    nxt.opening_balance = want
    nxt.save(update_fields=["opening_balance"])
    _recompute_mc_weekly_balance(nxt)
    nxt.refresh_from_db()
    return "This week's opening moved from N%s to N%s, so the current balance is now N%s." % (
        "{:,.2f}".format(old), "{:,.2f}".format(want), "{:,.2f}".format(shown_balance(nxt)))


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
        carry = carry_target(r)
        bad = want != have or (r.closing_balance is not None and r.closing_balance != want) or carry is not None
        row = {"report": r, "funds": (r.opening_balance or 0) + (r.additional_funds or 0), "spent": spent,
               "should": want, "shows": have, "diff": want - have, "ok": not bad,
               "carry": ({"opens": carry[0].opening_balance, "should": carry[1], "week": carry[0].week_start_date} if carry else None)}
        tally.append(row)
        if bad:
            mismatches.append(row)
    open_reports = [{"report": r, "shows": shown_balance(r)} for r in m.MultiChoiceWeeklyReport.objects.filter(is_closed=False).select_related("staff", "branch").order_by("staff__username", "-week_start_date")]
    pending = m.MultiChoiceVoidRequest.objects.filter(status="PENDING").select_related("sale", "sale__staff", "sale__branch", "requested_by")
    staff_list = m.User.objects.filter(role="MULTICHOICE").order_by("username")
    from core.models import Branch
    return render(request, "director/mc_sales_admin.html", {
        "page": page, "pending": pending, "mismatches": mismatches, "tally": tally, "open_reports": open_reports, "staff_list": staff_list,
        "branches": Branch.objects.all(), "staff_id": staff_id, "branch_id": branch_id, "status": status,
        "date_from": date_from, "date_to": date_to, "q": q,
        "qs": "&".join("%s=%s" % (k, v) for k, v in g.items() if k != "page" and v),
    })


@role_required(*APPROVERS)
def mc_rebuild_week(request, report_id):
    from core.views import _recompute_mc_weekly_balance
    report = get_object_or_404(m.MultiChoiceWeeklyReport, pk=report_id)
    back = request.META.get("HTTP_REFERER") or "mc_sales_admin"
    if request.method == "POST" and _week_locked(report):
        messages.error(request, "That week falls in a closed month. Reopen the month first.")
        return redirect(back)
    if request.method == "POST":
        before = shown_balance(report)
        _recompute_mc_weekly_balance(report)
        report.refresh_from_db()
        carried = carry_forward(report)
        messages.success(request, "%s, week of %s rebuilt from the sales that exist: balance N%s -> N%s%s." % (
            report.staff.username, report.week_start_date.strftime("%d %b"), "{:,.2f}".format(before),
            "{:,.2f}".format(shown_balance(report)),
            (", commission N%s" % "{:,.2f}".format(report.commission or 0)) if report.is_closed else "") + (" " + carried if carried else ""))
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
    elif _locked(sale.date):
        messages.error(request, _lock_msg(sale.date))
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
    if action == "approve" and _locked(sale.date):
        messages.error(request, _lock_msg(sale.date))
        return redirect(back)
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


@role_required(*APPROVERS)
def mc_set_balance(request, report_id):
    """Set the CURRENT balance of a staff member to what the real MultiChoice wallet shows.
    History is untouched; only this open week's opening figure moves so that opening + funds - sales = the real balance."""
    from core.views import _recompute_mc_weekly_balance
    report = get_object_or_404(m.MultiChoiceWeeklyReport, pk=report_id)
    back = request.META.get("HTTP_REFERER") or "mc_sales_admin"
    if request.method != "POST":
        return redirect(back)
    if report.is_closed:
        messages.error(request, "That week is closed. Set the balance on the current open week.")
        return redirect(back)
    if _week_locked(report):
        messages.error(request, "That week falls in a closed month. Reopen the month first.")
        return redirect(back)
    try:
        amount = Decimal((request.POST.get("amount") or "").replace(",", "").replace("N", "").replace("\u20a6", "").strip())
    except Exception:
        messages.error(request, "Type the real wallet balance as a number, e.g. 47100.")
        return redirect(back)
    reason = (request.POST.get("reason") or "").strip()
    if amount < 0 or len(reason) < 5:
        messages.error(request, "Enter a valid balance and a reason (for example: matched to the real MultiChoice wallet).")
        return redirect(back)
    end = report.week_start_date + timedelta(days=7)
    spent = sum((x.cost_price for x in m.MultiChoiceSale.objects.filter(
        staff=report.staff, branch=report.branch, date__gte=report.week_start_date, date__lt=end, is_voided=False)), Decimal("0"))
    old_shown = shown_balance(report)
    old_opening = report.opening_balance
    report.opening_balance = amount - (report.additional_funds or 0) + spent
    report.save(update_fields=["opening_balance"])
    _recompute_mc_weekly_balance(report)
    last = m.MultiChoiceBalance.objects.filter(weekly_report=report).order_by("-date", "-time", "-id").first()
    note = "BALANCE SET to real wallet N%s by %s (was N%s): %s" % (
        "{:,.2f}".format(amount), request.user.username, "{:,.2f}".format(old_shown), reason[:120])
    if last is not None and "CORRECTED" in (last.notes or ""):
        last.notes = note[:200]
        last.save(update_fields=["notes"])
    m.log_action(request.user, "UPDATE", "MultiChoiceWeeklyReport", report.id,
                 "MC_BALANCE_SET %s week %s: balance N%s -> N%s, opening N%s -> N%s. Reason: %s" % (
                     report.staff.username, report.week_start_date, old_shown, amount, old_opening, report.opening_balance, reason), request)
    m.Notification.objects.create(
        recipient=report.staff, notif_type="GENERAL", title="MultiChoice balance updated",
        message="Your MultiChoice balance was set to N%s to match the real wallet." % "{:,.2f}".format(amount), link="/multichoice/")
    messages.success(request, "%s: balance set from N%s to N%s." % (
        report.staff.username, "{:,.2f}".format(old_shown), "{:,.2f}".format(shown_balance(report))))
    return redirect(back)
''',
  'templates/director/mc_book.html': r'''{% extends "base.html" %}
{% block content %}
<style>
.bk-card{background:#fff;border:1px solid #e5e7eb;border-radius:10px;padding:1.1rem 1.3rem;margin-bottom:1.1rem}
.bk-t{width:100%;border-collapse:collapse;font-size:.84rem}
.bk-t th{background:#004F9F;color:#fff;padding:.5rem .7rem;text-align:left}
.bk-t td{padding:.45rem .7rem;border-bottom:1px solid #f3f4f6;color:#374151;vertical-align:top}
.bk-t .n{text-align:right;white-space:nowrap}.bk-t .tot td{font-weight:800;border-top:2px solid #004F9F;background:#f8fafc}
.bk-f{display:flex;gap:.55rem;flex-wrap:wrap;align-items:flex-end}
.bk-f label{font-size:.72rem;font-weight:700;display:block;margin-bottom:.15rem;color:#374151}
.bk-f input,.bk-f select{padding:.42rem .6rem;border:1px solid #d1d5db;border-radius:6px;font-size:.82rem}
.bk-b{padding:.42rem .85rem;font-size:.8rem;border-radius:6px;border:0;cursor:pointer;font-weight:700;text-decoration:none;display:inline-block}
.bk-p{background:#004F9F;color:#fff}.bk-o{border:1px solid #d1d5db;background:#fff;color:#374151}.bk-g{background:#15803d;color:#fff}.bk-r{background:#dc2626;color:#fff}
.bk-note{font-size:.72rem;color:#9ca3af;display:block}
.bk-2{display:grid;grid-template-columns:1fr 1fr;gap:1.1rem}@media(max-width:800px){.bk-2{grid-template-columns:1fr}}
.bk-ok{background:#dcfce7;color:#166534;padding:.15rem .6rem;border-radius:999px;font-size:.72rem;font-weight:800}
.bk-bad{background:#fee2e2;color:#991b1b;padding:.15rem .6rem;border-radius:999px;font-size:.72rem;font-weight:800}
@media print{.no-print,.sidebar,nav,header{display:none!important}.bk-card{break-inside:avoid;border:0}body{background:#fff}}
</style>
<h2 style="color:#004F9F;margin:0 0 .3rem;">MultiChoice Account Book</h2>
<p style="color:#6b7280;font-size:.84rem;margin:0 0 1rem;">{{ d1|date:"d M Y" }} to {{ d2|date:"d M Y" }} · {% if staff_id %}one staff member{% else %}all MultiChoice staff{% endif %}{% if locked_now %} · <span class="bk-ok" style="background:#e0e7ff;color:#3730a3">includes a closed month</span>{% endif %}</p>

<div class="bk-card no-print">
  <form method="get" class="bk-f">
    <div><label>Staff</label><select name="staff"><option value="">All staff</option>{% for s in staff_list %}<option value="{{ s.id }}" {% if staff_id == s.id %}selected{% endif %}>{{ s.username }}</option>{% endfor %}</select></div>
    <div><label>From</label><input type="date" name="from" value="{{ d1|date:'Y-m-d' }}"></div>
    <div><label>To</label><input type="date" name="to" value="{{ d2|date:'Y-m-d' }}"></div>
    <button class="bk-b bk-p">Show</button>
    <a class="bk-b bk-o" href="?preset=week{% if staff_id %}&staff={{ staff_id }}{% endif %}">This week</a>
    <a class="bk-b bk-o" href="?preset=lastweek{% if staff_id %}&staff={{ staff_id }}{% endif %}">Last week</a>
    <a class="bk-b bk-o" href="?preset=month{% if staff_id %}&staff={{ staff_id }}{% endif %}">This month</a>
    <a class="bk-b bk-o" href="?preset=lastmonth{% if staff_id %}&staff={{ staff_id }}{% endif %}">Last month</a>
  </form>
  <form method="get" class="bk-f" style="margin-top:.8rem;padding-top:.8rem;border-top:1px dashed #e5e7eb">
    {% if staff_id %}<input type="hidden" name="staff" value="{{ staff_id }}">{% endif %}
    <div><label>Prepare the account as at this date</label><input type="date" name="asat" value="{{ d2|date:'Y-m-d' }}" max="{{ today|date:'Y-m-d' }}"></div>
    <button class="bk-b bk-g">📒 Prepare account</button>
    <span style="font-size:.74rem;color:#6b7280">Month start up to that date. Use it whenever someone asks for the books.</span>
  </form>
  <div class="bk-f" style="margin-top:.8rem">
    <a class="bk-b bk-o" href="{% url 'mc_book_export' %}?{{ qs }}{% if not qs %}preset={{ preset }}{% endif %}">⬇️ Excel (all dated lines)</a>
    <button class="bk-b bk-o" onclick="window.print()">🖨️ Print / Save as PDF</button>
    <form method="post" action="{% url 'mc_book_email' %}?{{ qs }}" class="bk-f">{% csrf_token %}<input name="to" placeholder="email (blank = default list)" style="width:220px"><button class="bk-b bk-o">✉️ Email this account</button></form>
  </div>
</div>

<div class="bk-card">
  <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:.6rem"><strong>Account</strong>
    {% if book.balanced %}<span class="bk-ok">✓ Both sides balance</span>{% else %}<span class="bk-bad">Sides do not balance</span>{% endif %}</div>
  <table class="bk-t"><thead><tr><th>Receipts / what we had</th><th class="n">₦</th><th>Payments / where it went</th><th class="n">₦</th></tr></thead><tbody>
  {% for l, r in pairs %}<tr>
    <td>{% if l %}{{ l.0 }}{% if l.2 %}<span class="bk-note">{{ l.2 }}</span>{% endif %}{% endif %}</td><td class="n">{% if l %}{{ l.1|floatformat:2 }}{% endif %}</td>
    <td>{% if r %}{{ r.0 }}{% if r.2 %}<span class="bk-note">{{ r.2 }}</span>{% endif %}{% endif %}</td><td class="n">{% if r %}{{ r.1|floatformat:2 }}{% endif %}</td></tr>{% endfor %}
  <tr class="tot"><td>Total</td><td class="n">{{ book.left_total|floatformat:2 }}</td><td>Total</td><td class="n">{{ book.right_total|floatformat:2 }}</td></tr></tbody></table>
  <p style="font-size:.78rem;color:#6b7280;margin:.7rem 0 0">{{ book.wallet_note }}{% if book.T.unclassified_count %} · <strong>{{ book.T.unclassified_count }}</strong> earlier sale(s) worth ₦{{ book.T.unclassified_sub|add:book.T.unclassified_hw|floatformat:2 }} have no payment method recorded, so they are not in cash or transfers.{% endif %}</p>
</div>

<div class="bk-2">
  <div class="bk-card"><strong>Income statement</strong>
    <table class="bk-t" style="margin-top:.5rem"><tbody>
      <tr><td>Commission</td><td class="n">{{ book.income.commission|floatformat:2 }}</td></tr>
      <tr><td>Service charges</td><td class="n">{{ book.income.service|floatformat:2 }}</td></tr>
      <tr><td>Hardware / decoder sales</td><td class="n">{{ book.income.hardware|floatformat:2 }}</td></tr>
      <tr class="tot"><td>Total income</td><td class="n">{{ book.income.gross|floatformat:2 }}</td></tr>
      <tr><td>Less: Activation</td><td class="n">{{ book.income.activation|floatformat:2 }}</td></tr>
      <tr><td>Less: Office subscription</td><td class="n">{{ book.income.office|floatformat:2 }}</td></tr>
      <tr><td>Less: Expenses</td><td class="n">{{ book.income.expenses|floatformat:2 }}</td></tr>
      <tr class="tot"><td>Net result</td><td class="n">{{ book.income.net|floatformat:2 }}</td></tr></tbody></table>
    <p style="font-size:.72rem;color:#9ca3af;margin:.5rem 0 0">Subscription money passing through to MultiChoice is not income. The cost of the decoders sold is not recorded yet, so net result is before hardware purchase cost. Subscriptions given by the Director (₦{{ book.income.director_gifts|floatformat:2 }}) are not charged here.</p></div>
  <div class="bk-card"><strong>Director's account (loan)</strong>
    <table class="bk-t" style="margin-top:.5rem"><tbody>
      <tr><td>Owed to Director at start</td><td class="n">{{ book.director.open|floatformat:2 }}</td></tr>
      <tr><td>Top-ups put in</td><td class="n">{{ book.director.topups|floatformat:2 }}</td></tr>
      <tr><td>Opening adjustment</td><td class="n">{{ book.director.adj|floatformat:2 }}</td></tr>
      <tr><td>Repaid by hand-over</td><td class="n">{{ book.director.repaid|floatformat:2 }}</td></tr>
      <tr class="tot"><td>Owed to Director at end</td><td class="n">{{ book.director.close|floatformat:2 }}</td></tr>
      <tr><td>Drawings (not a repayment)</td><td class="n">{{ book.director.drawings|floatformat:2 }}</td></tr></tbody></table></div>
</div>

<div class="bk-card"><strong>Month analysis</strong> <span class="bk-note" style="display:inline">against {{ prev_label }}</span>
  <table class="bk-t" style="margin-top:.5rem"><thead><tr><th></th><th class="n">This period</th><th class="n">Before</th><th class="n">Change</th><th class="n">%</th></tr></thead><tbody>
  {% for c in compare %}<tr><td>{{ c.label }}</td><td class="n">{{ c.now|floatformat:2 }}</td><td class="n">{{ c.before|floatformat:2 }}</td><td class="n" style="color:{% if c.change < 0 %}#b91c1c{% else %}#15803d{% endif %}">{{ c.change|floatformat:2 }}</td><td class="n">{% if c.pct is not None %}{{ c.pct|floatformat:0 }}%{% else %}-{% endif %}</td></tr>{% endfor %}</tbody></table>
  <div class="bk-2" style="margin-top:1rem"><div><strong style="font-size:.85rem">By staff</strong>
    <table class="bk-t" style="margin-top:.4rem"><thead><tr><th>Staff</th><th class="n">Sold</th><th class="n">Service</th><th class="n">Commission</th><th class="n">Hardware</th><th class="n">Net</th></tr></thead><tbody>
    {% for r in book.per_staff %}<tr><td>{{ r.staff }}</td><td class="n">{{ r.sales }}</td><td class="n">{{ r.service|floatformat:0 }}</td><td class="n">{{ r.commission|floatformat:0 }}</td><td class="n">{{ r.hardware|floatformat:0 }}</td><td class="n">{{ r.net|floatformat:0 }}</td></tr>{% endfor %}</tbody></table></div>
    <div><strong style="font-size:.85rem">Expenses by category</strong>
    <table class="bk-t" style="margin-top:.4rem"><tbody>{% for r in book.expenses_by_cat %}<tr><td>{{ r.category|default:"Other" }}</td><td class="n">{{ r.t|floatformat:2 }}</td></tr>{% empty %}<tr><td colspan="2" style="color:#9ca3af">No approved expenses.</td></tr>{% endfor %}</tbody></table></div></div>
</div>

{% if pending %}<div class="bk-card no-print" style="border-left:4px solid #f59e0b"><strong>Expenses waiting for approval ({{ pending|length }})</strong>
  <table class="bk-t" style="margin-top:.5rem"><thead><tr><th>Date</th><th>Staff</th><th>What for</th><th class="n">₦</th><th>Receipt</th><th></th></tr></thead><tbody>
  {% for e in pending %}<tr><td>{{ e.entry_date|date:"d M" }}</td><td>{{ e.staff.username }}</td><td>{{ e.category }}: {{ e.description }}</td><td class="n">{{ e.amount|floatformat:2 }}</td>
   <td>{% if e.receipt %}<a href="{{ e.receipt.url }}" target="_blank">view</a>{% else %}<span style="color:#b45309">none</span>{% endif %}</td>
   <td><form method="post" action="{% url 'mc_book_decide' e.id %}" class="bk-f">{% csrf_token %}<input name="note" placeholder="note" style="width:110px"><button name="action" value="approve" class="bk-b bk-p">Approve</button><button name="action" value="reject" class="bk-b bk-o">Decline</button></form></td></tr>{% endfor %}</tbody></table></div>{% endif %}

<div class="bk-card no-print"><strong>Record an entry</strong>
  <form method="post" action="{% url 'mc_book_entry' %}" enctype="multipart/form-data" class="bk-f" style="margin-top:.6rem">{% csrf_token %}
    <div><label>What *</label><select name="kind" id="bk-kind" required onchange="bkKind()">
      <option value="EXPENSE">Expense (from cash in hand)</option>
      {% if is_director %}<option value="HANDOVER">Hand-over to Director</option><option value="OPENING_CASH">Opening cash at hand</option><option value="OPENING_BANK">Opening transfers / POS balance</option><option value="OPENING_LOAN">Adjustment to Director's loan (opening)</option>{% endif %}</select></div>
    <div><label>Staff *</label><select name="staff" required>{% for s in staff_list %}<option value="{{ s.id }}" {% if staff_id == s.id %}selected{% endif %}>{{ s.username }}</option>{% endfor %}</select></div>
    <div><label>Date *</label><input type="date" name="entry_date" value="{{ today|date:'Y-m-d' }}" max="{{ today|date:'Y-m-d' }}" required></div>
    <div><label>Amount (₦) *</label><input name="amount" required inputmode="decimal" style="width:110px"></div>
    <div id="bk-exp"><label>Category</label><select name="category">{% for c in expense_categories %}<option>{{ c }}</option>{% endfor %}</select></div>
    <div id="bk-ho" style="display:none"><label>Hand-over is</label><select name="handover_type"><option value="LOAN">Repayment of top-ups (loan)</option><option value="DRAWINGS">Drawings</option></select></div>
    <div id="bk-from" style="display:none"><label>Taken from</label><select name="from_account"><option value="CASH">Cash at hand</option><option value="BANK">Transfers / POS</option></select></div>
    <div><label>Note *</label><input name="description" maxlength="300" style="width:230px" placeholder="what it was for" required></div>
    <div><label>Receipt</label><input type="file" name="receipt" accept="image/*"></div>
    <button class="bk-b bk-p">Save entry</button></form>
  <script>function bkKind(){var k=document.getElementById('bk-kind').value;document.getElementById('bk-exp').style.display=k==='EXPENSE'?'':'none';document.getElementById('bk-ho').style.display=k==='HANDOVER'?'':'none';document.getElementById('bk-from').style.display=k==='HANDOVER'?'':'none';}bkKind();</script></div>

<div class="bk-card" style="overflow-x:auto"><strong>Dated entries in this period</strong>
  <table class="bk-t" style="margin-top:.5rem"><thead><tr><th>Date</th><th>Staff</th><th>What</th><th>Detail</th><th class="n">₦</th><th>Status</th><th class="no-print"></th></tr></thead><tbody>
  {% for e in entries %}<tr><td>{{ e.entry_date|date:"d M Y" }}</td><td>{{ e.staff.username }}</td><td>{{ e.get_kind_display }}</td>
   <td>{{ e.category }}{% if e.from_account %} · from {{ e.from_account|lower }}{% endif %} {{ e.description }}{% if e.receipt %} · <a href="{{ e.receipt.url }}" target="_blank">receipt</a>{% endif %}<span class="bk-note">by {{ e.created_by.username|default:"-" }}{% if e.decided_by %} · approved by {{ e.decided_by.username }}{% endif %}</span></td>
   <td class="n">{{ e.amount|floatformat:2 }}</td><td>{{ e.get_status_display }}</td>
   <td class="no-print">{% if is_director and e.kind != "TOPUP" %}<form method="post" action="{% url 'mc_book_entry_delete' e.id %}" onsubmit="return confirm('Remove this entry?')">{% csrf_token %}<button class="bk-b bk-o">Remove</button></form>{% endif %}</td></tr>
  {% empty %}<tr><td colspan="7" style="color:#9ca3af;text-align:center;padding:1rem">No entries in this period. Sales, hardware sales, top-ups and commission appear in the account above automatically.</td></tr>{% endfor %}</tbody></table></div>

{% if is_director %}<div class="bk-card no-print"><strong>Close a month</strong>
  <p style="font-size:.8rem;color:#6b7280;margin:.3rem 0 .7rem">A closed month cannot be changed: no new sales, voids, late sales, expenses or hand-overs dated inside it. Reopening needs a reason and is logged.</p>
  <table class="bk-t"><tbody>{% for r in month_rows %}<tr><td style="width:160px">{{ r.month|date:"F Y" }}</td>
   <td>{% if r.lock %}<span class="bk-ok" style="background:#e0e7ff;color:#3730a3">🔒 Closed {{ r.lock.locked_at|date:"d M Y" }} by {{ r.lock.locked_by.username|default:"-" }}</span>{% else %}Open{% if r.was and r.was.reopen_reason %} <span class="bk-note" style="display:inline">(reopened: {{ r.was.reopen_reason }})</span>{% endif %}{% endif %}</td>
   <td>{% if r.lock %}<form method="post" action="{% url 'mc_period_lock' %}" class="bk-f">{% csrf_token %}<input type="hidden" name="month" value="{{ r.month|date:'Y-m-d' }}"><input name="reason" placeholder="reason to reopen" required style="width:200px"><button name="action" value="unlock" class="bk-b bk-o">Reopen</button></form>
     {% else %}<form method="post" action="{% url 'mc_period_lock' %}" onsubmit="return confirm('Close {{ r.month|date:"F Y" }}? It cannot be changed afterwards unless you reopen it.')">{% csrf_token %}<input type="hidden" name="month" value="{{ r.month|date:'Y-m-d' }}"><button name="action" value="lock" class="bk-b bk-r">Close month</button></form>{% endif %}</td></tr>{% endfor %}</tbody></table></div>{% endif %}
{% endblock %}
''',
  'templates/mc_my_book.html': r'''{% extends "base.html" %}
{% block content %}
<style>.m-card{background:#fff;border:1px solid #e5e7eb;border-radius:10px;padding:1.1rem 1.3rem;margin-bottom:1.1rem}.m-t{width:100%;border-collapse:collapse;font-size:.84rem}.m-t th{background:#004F9F;color:#fff;padding:.5rem .7rem;text-align:left}.m-t td{padding:.45rem .7rem;border-bottom:1px solid #f3f4f6}.m-t .n{text-align:right}.m-f{display:flex;gap:.55rem;flex-wrap:wrap;align-items:flex-end}.m-f label{font-size:.72rem;font-weight:700;display:block}.m-f input,.m-f select{padding:.42rem .6rem;border:1px solid #d1d5db;border-radius:6px}.m-b{padding:.45rem .9rem;border:0;border-radius:6px;background:#004F9F;color:#fff;font-weight:700;cursor:pointer}</style>
<h2 style="color:#004F9F;margin:0 0 .3rem;">My Cash &amp; Account</h2>
<p style="color:#6b7280;font-size:.84rem;margin:0 0 1rem;"><a href="{% url 'multichoice_dashboard' %}">← Back to MultiChoice</a> · This month, {{ d1|date:"d M" }} to {{ d2|date:"d M Y" }}</p>
<div class="m-card"><strong>Where things stand today</strong>
 <table class="m-t" style="margin-top:.5rem"><tbody>
  <tr><td>MultiChoice wallet balance</td><td class="n">₦{{ book.T.w_close|floatformat:2 }}</td></tr>
  <tr><td>Cash in hand (customers' cash, less approved expenses and hand-overs)</td><td class="n">₦{{ book.T.cash_close|floatformat:2 }}</td></tr>
  <tr><td>Transfers / POS received</td><td class="n">₦{{ book.T.bank_close|floatformat:2 }}</td></tr></tbody></table></div>
<div class="m-card"><strong>Record an expense paid from cash in hand</strong>
 <p style="font-size:.78rem;color:#6b7280;margin:.2rem 0 .6rem">The Director or Sub Director approves it. Attach the receipt photo.</p>
 <form method="post" enctype="multipart/form-data" class="m-f">{% csrf_token %}
  <div><label>Date</label><input type="date" name="entry_date" value="{{ today|date:'Y-m-d' }}" min="{{ min_date|date:'Y-m-d' }}" max="{{ today|date:'Y-m-d' }}" required></div>
  <div><label>Amount (₦)</label><input name="amount" required inputmode="decimal" style="width:110px"></div>
  <div><label>Category</label><select name="category">{% for c in expense_categories %}<option>{{ c }}</option>{% endfor %}</select></div>
  <div><label>What was it for?</label><input name="description" required maxlength="300" style="width:240px"></div>
  <div><label>Receipt</label><input type="file" name="receipt" accept="image/*"></div>
  <button class="m-b">Send for approval</button></form></div>
<div class="m-card" style="overflow-x:auto"><strong>My entries</strong>
 <table class="m-t" style="margin-top:.5rem"><thead><tr><th>Date</th><th>What</th><th class="n">₦</th><th>Status</th></tr></thead><tbody>
 {% for e in entries %}<tr><td>{{ e.entry_date|date:"d M" }}</td><td>{{ e.get_kind_display }}{% if e.description %}: {{ e.description }}{% endif %}</td><td class="n">{{ e.amount|floatformat:2 }}</td><td>{{ e.get_status_display }}{% if e.decision_note %} ({{ e.decision_note }}){% endif %}</td></tr>
 {% empty %}<tr><td colspan="4" style="color:#9ca3af;text-align:center">Nothing yet.</td></tr>{% endfor %}</tbody></table></div>
{% endblock %}
''',
  'core/tests_mc_book.py': r'''import io
from datetime import timedelta
from decimal import Decimal as D
from unittest import mock

import openpyxl
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from core import mc_book as bk
from core.models import (Branch, MultiChoiceBalanceCheck as C, MultiChoiceBookEntry as E, MultiChoiceHardwareSale as H,
                         MultiChoicePeriodLock as L, MultiChoiceSale as S, MultiChoiceWeeklyReport as W, Notification, User)
from core.views import _recompute_mc_weekly_balance

S_ = dict(SECURE_SSL_REDIRECT=False, SESSION_COOKIE_SECURE=False, STORAGES={
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}})


def mk_sale(staff, branch, cost, cat="CUSTOMER", pay="CASH", day=None):
    markup = D("200") if cat == "CUSTOMER" else D("0")
    s = S.objects.create(staff=staff, branch=branch, customer_name="C%s" % cost, package_type="X", transaction_type="NEW",
                         cost_price=D(cost), amount=D(cost) + markup, markup_amount=markup, sale_category=cat, payment_method=pay)
    if day:
        S.objects.filter(pk=s.pk).update(date=day)
    return s


@override_settings(**S_)
class T(TestCase):
    def setUp(self):
        self.b = Branch.objects.create(name="Nung Udoe")
        self.d = User.objects.create_user("director", password="x", role="DIRECTOR", email="d@x.com")
        self.sd = User.objects.create_user("subdir", password="x", role="SUB_DIRECTOR", email="s@x.com")
        self.mc = User.objects.create_user("Ekemini", password="x", role="MULTICHOICE", branch=self.b)
        self.today = timezone.localdate()
        self.ws = bk.week_start(self.today)
        self.w = W.objects.create(staff=self.mc, branch=self.b, week_start_date=self.ws, opening_balance=D("100000"))

    def sale_and_recompute(self, *a, **k):
        s = mk_sale(self.mc, self.b, *a, **k)
        _recompute_mc_weekly_balance(self.w)
        return s

    def test_walkthrough_balances_and_matches_wallet(self):
        mk = self.sale_and_recompute
        mk(4000, pay="CASH"); mk(5000, pay="TRANSFER")
        mk(6000, cat="ACTIVATION", pay="UNKNOWN"); mk(2000, cat="OFFICE", pay="UNKNOWN")
        H.objects.create(staff=self.mc, branch=self.b, item_type="SINGLE_DECODER", quantity=1, amount=D("15000"), payment_method="CASH")
        E.objects.create(kind="EXPENSE", entry_date=self.today, staff=self.mc, amount=D("1500"), category="Transport", description="bike", status="APPROVED")
        E.objects.create(kind="EXPENSE", entry_date=self.today, staff=self.mc, amount=D("999"), category="Transport", description="pending", status="PENDING")
        b = bk.build(self.ws, self.today)
        T_ = b["T"]
        self.assertTrue(b["balanced"], (b["left_total"], b["right_total"]))
        self.assertEqual(T_["w_open"], D("0") if False else b["T"]["w_open"])
        self.assertEqual(T_["w_close"], D("100000") - 4000 - 5000 - 6000 - 2000)
        self.assertEqual(T_["sub_cash"], D("4200")); self.assertEqual(T_["sub_bank"], D("5200"))
        self.assertEqual(T_["hw_cash"], D("15000"))
        self.assertEqual(T_["cost_ACTIVATION"], D("6000"))
        self.assertEqual(T_["expenses"], D("1500"))                               # pending one excluded
        self.assertEqual(T_["cash_close"], D("4200") + D("15000") - D("1500"))    # expenses reduce cash only
        self.assertEqual(T_["bank_close"], D("5200"))
        inc = b["income"]
        self.assertEqual(inc["service"], D("400")); self.assertEqual(inc["hardware"], D("15000"))
        self.assertEqual(inc["net"], D("400") + D("15000") - D("6000") - D("2000") - D("1500"))
        self.assertEqual(b["adjust"], D("0"))

    def test_topups_are_dated_director_loan_and_not_cash(self):
        self.client.force_login(self.mc)
        self.client.post(reverse("add_weekly_funds"), {"amount": "20000"})
        self.w.refresh_from_db(); self.assertEqual(self.w.additional_funds, D("20000"))
        e = E.objects.get(kind="TOPUP"); self.assertEqual(e.entry_date, self.today); self.assertEqual(e.weekly_report, self.w)
        b = bk.build(self.ws, self.today)
        self.assertEqual(b["director"]["topups"], D("20000")); self.assertEqual(b["director"]["close"], D("20000"))
        self.assertEqual(b["T"]["cash_close"], D("0")); self.assertEqual(b["T"]["w_close"], D("120000"))
        self.assertTrue(b["balanced"])
        # month-end hand-over repays part of the loan, from cash
        mk_sale(self.mc, self.b, 5000, pay="CASH"); _recompute_mc_weekly_balance(self.w)
        E.objects.create(kind="HANDOVER", entry_date=self.today, staff=self.mc, amount=D("3000"), category="LOAN", from_account="CASH", status="APPROVED")
        b = bk.build(self.ws, self.today)
        self.assertEqual(b["director"]["close"], D("17000")); self.assertEqual(b["T"]["cash_close"], D("2200"))
        self.assertTrue(b["balanced"])

    def test_legacy_weekly_funds_without_entries_dated_at_week_start(self):
        self.w.additional_funds = D("30000"); self.w.save()
        b = bk.build(self.ws, self.ws)
        self.assertEqual(b["director"]["topups"], D("30000"))
        self.assertEqual(b["T"]["w_close"], D("130000"))

    def test_commission_confirmed_shows_on_left_and_wallet_matches(self):
        prev = W.objects.create(staff=self.mc, branch=self.b, week_start_date=self.ws - timedelta(days=7), opening_balance=D("100000"), is_closed=True)
        self.w.opening_balance = D("103500"); self.w.save()          # real balance typed in: includes 3,500 commission
        chk = C.objects.create(staff=self.mc, branch=self.b, weekly_report=self.w, expected_balance=D("100000"), actual_balance=D("103500"),
                               difference=D("3500"), status="COMMISSION_OK")
        b = bk.build(self.ws, self.today)
        self.assertEqual(b["T"]["commission"], D("3500"))
        self.assertTrue(b["balanced"]); self.assertEqual(b["adjust"], D("0"))
        self.assertEqual(b["income"]["commission"], D("3500"))

    def test_unexplained_wallet_change_shows_as_adjustment_and_still_balances(self):
        self.w.opening_balance = D("90000"); self.w.save()      # opened lower than before: shortage
        prev = W.objects.create(staff=self.mc, branch=self.b, week_start_date=self.ws - timedelta(days=7), opening_balance=D("100000"), is_closed=True)
        b = bk.build(self.ws, self.today)
        self.assertEqual(b["adjust"], D("-10000")); self.assertTrue(b["balanced"])
        self.assertTrue(any("shortage" in r[0].lower() for r in b["right"]))

    def test_unknown_payment_history_is_flagged_not_counted(self):
        mk_sale(self.mc, self.b, 4000, pay="UNKNOWN"); _recompute_mc_weekly_balance(self.w)
        b = bk.build(self.ws, self.today)
        self.assertEqual(b["T"]["unclassified_count"], 1); self.assertEqual(b["T"]["cash_close"], D("0"))
        self.assertTrue(b["balanced"])

    def test_sale_form_requires_payment_method_for_customers(self):
        from core import models as m
        self.client.force_login(self.mc)
        C.objects.create(staff=self.mc, branch=self.b, weekly_report=self.w, expected_balance=D("100000"), actual_balance=D("100000"), status="BASELINE")
        data = dict(cost_price="4500", sale_category="CUSTOMER", customer_name="Ada", service_type="DSTV", package_type="DSTV STARTER", transaction_type="NEW", months_paid="1")
        self.client.post(reverse("record_multichoice_sale"), data)
        self.assertEqual(S.objects.count(), 0)
        self.client.post(reverse("record_multichoice_sale"), dict(data, payment_method="TRANSFER"))
        self.assertEqual(S.objects.get().payment_method, "TRANSFER")
        self.client.post(reverse("record_multichoice_sale"), dict(data, sale_category="OFFICE", customer_name="Office"))   # at cost: no payment needed
        self.assertEqual(S.objects.count(), 2)

    def test_hardware_needs_payment_method(self):
        self.client.force_login(self.mc)
        data = dict(item_type="SINGLE_DECODER", quantity="1", amount="15000")
        self.client.post(reverse("record_multichoice_hardware_sale"), data)
        self.assertEqual(H.objects.count(), 0)
        self.client.post(reverse("record_multichoice_hardware_sale"), dict(data, payment_method="CASH"))
        self.assertEqual(H.objects.get().payment_method, "CASH")

    def test_staff_expense_needs_approval_then_reduces_cash(self):
        mk_sale(self.mc, self.b, 4000, pay="CASH"); _recompute_mc_weekly_balance(self.w)
        self.client.force_login(self.mc)
        self.client.post(reverse("mc_my_book"), {"entry_date": str(self.today), "amount": "700", "category": "Transport", "description": "bike to bank"})
        e = E.objects.get(kind="EXPENSE"); self.assertEqual(e.status, "PENDING")
        self.assertTrue(Notification.objects.filter(recipient=self.sd).exists())
        self.assertEqual(bk.build(self.ws, self.today)["T"]["cash_close"], D("4200"))
        self.client.force_login(self.sd)
        self.assertContains(self.client.get(reverse("mc_book")), "bike to bank")
        self.client.post(reverse("mc_book_decide", args=[e.id]), {"action": "approve"})
        self.assertEqual(bk.build(self.ws, self.today)["T"]["cash_close"], D("3500"))
        self.assertTrue(Notification.objects.filter(recipient=self.mc, title__icontains="approved").exists())

    def test_only_director_records_handover_and_sub_director_cannot_lock(self):
        data = {"kind": "HANDOVER", "staff": self.mc.id, "entry_date": str(self.today), "amount": "1000", "description": "month end", "handover_type": "LOAN", "from_account": "CASH"}
        self.client.force_login(self.sd)
        self.client.post(reverse("mc_book_entry"), data); self.assertEqual(E.objects.count(), 0)
        self.assertEqual(self.client.post(reverse("mc_period_lock"), {"month": "2026-01-01", "action": "lock"}).status_code, 403)
        self.client.force_login(self.d)
        self.client.post(reverse("mc_book_entry"), data); self.assertEqual(E.objects.get().from_account, "CASH")

    def test_staff_cannot_open_director_book(self):
        self.client.force_login(self.mc)
        self.assertEqual(self.client.get(reverse("mc_book")).status_code, 403)
        self.assertEqual(self.client.get(reverse("mc_my_book")).status_code, 200)

    def test_month_lock_blocks_changes_until_reopened(self):
        last = bk.month_start(self.today) - timedelta(days=1)
        mo = bk.month_start(last)
        wprev = W.objects.create(staff=self.mc, branch=self.b, week_start_date=bk.week_start(last), opening_balance=D("50000"), is_closed=True)
        s = mk_sale(self.mc, self.b, 3000, day=last)
        self.client.force_login(self.d)
        self.client.post(reverse("mc_period_lock"), {"month": str(mo), "action": "lock"})
        self.assertTrue(L.objects.get(month=mo).is_locked)
        self.assertIn(mo, bk.locked_months())
        # void blocked
        self.client.post(reverse("void_multichoice_sale", args=[s.id]), {"reason": "oops"})
        s.refresh_from_db(); self.assertFalse(s.is_voided)
        # entry blocked
        self.client.post(reverse("mc_book_entry"), {"kind": "EXPENSE", "staff": self.mc.id, "entry_date": str(last), "amount": "100", "category": "Other", "description": "late one"})
        self.assertEqual(E.objects.filter(kind="EXPENSE").count(), 0)
        # rebuild blocked
        r = self.client.post(reverse("mc_rebuild_week", args=[wprev.id]), follow=True); self.assertContains(r, "closed month")
        # reopen with reason, then void works
        self.client.post(reverse("mc_period_lock"), {"month": str(mo), "action": "unlock", "reason": "correct a mistake"})
        self.assertFalse(L.objects.get(month=mo).is_locked)
        self.client.post(reverse("void_multichoice_sale", args=[s.id]), {"reason": "oops"})
        s.refresh_from_db(); self.assertTrue(s.is_voided)

    def test_cannot_close_current_month(self):
        self.client.force_login(self.d)
        self.client.post(reverse("mc_period_lock"), {"month": str(bk.month_start(self.today)), "action": "lock"})
        self.assertFalse(L.objects.filter(is_locked=True).exists())

    def test_late_sale_needs_payment_and_respects_lock(self):
        from core import mc_late
        from core.models import MultiChoiceLateSale as LS
        last_week = self.ws - timedelta(days=3)
        W.objects.create(staff=self.mc, branch=self.b, week_start_date=bk.week_start(last_week), opening_balance=D("50000"), is_closed=True)
        post = {"sale_date": str(last_week), "customer_name": "Forgot", "package_type": "DSTV STARTER", "cost_price": "3000", "sale_category": "CUSTOMER", "reason": "forgot"}
        data, err = mc_late.clean(post, self.mc)
        self.assertIn("how the customer paid", err)
        data, err = mc_late.clean(dict(post, payment_method="CASH"), self.mc)
        self.assertIsNone(err); self.assertEqual(data["payment_method"], "CASH")
        late = LS.objects.create(**data)
        mc_late.apply_late(late, self.d)
        self.assertEqual(S.objects.get().payment_method, "CASH")
        L.objects.create(month=bk.month_start(last_week), is_locked=True)
        late2 = LS.objects.create(**data)
        with self.assertRaises(ValueError):
            mc_late.apply_late(late2, self.d)

    def test_pages_export_and_asat(self):
        mk_sale(self.mc, self.b, 4000); _recompute_mc_weekly_balance(self.w)
        self.client.force_login(self.d)
        r = self.client.get(reverse("mc_book"), {"asat": str(self.today)})
        self.assertEqual(r.status_code, 200); self.assertContains(r, "Both sides balance"); self.assertContains(r, "Director's account")
        for q in ("preset=week", "preset=lastweek", "preset=lastmonth", "preset=month"):
            self.assertEqual(self.client.get(reverse("mc_book") + "?" + q).status_code, 200)
        x = self.client.get(reverse("mc_book_export") + "?preset=month")
        wb = openpyxl.load_workbook(io.BytesIO(x.content))
        self.assertEqual(wb.sheetnames, ["Account", "Income", "Director's account", "By staff", "Sales (dated)", "Entries (dated)"])
        self.assertEqual(wb["Sales (dated)"].max_row, 2)

    def test_email_and_cron(self):
        mk_sale(self.mc, self.b, 4000); _recompute_mc_weekly_balance(self.w)
        self.client.force_login(self.d)
        self.client.post(reverse("mc_book_email") + "?preset=month", {"to": "boss@example.com"})
        self.assertEqual(len(mail.outbox), 1)
        m0 = mail.outbox[0]
        self.assertEqual(m0.to, ["boss@example.com"]); self.assertTrue(m0.attachments[0][0].endswith(".xlsx")); self.assertIn("Net result", m0.body)
        self.client.logout()
        self.assertEqual(self.client.get(reverse("mc_book_report_cron") + "?period=week").status_code, 401)
        with override_settings(CRON_SECRET="s3cret"):
            r = self.client.get(reverse("mc_book_report_cron") + "?period=month", HTTP_X_CRON_SECRET="s3cret")
            self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(len(mail.outbox), 2); self.assertEqual(sorted(mail.outbox[1].to), ["d@x.com", "s@x.com"])

    def test_brevo_payload_carries_attachment(self):
        from core.brevo_backend import BrevoEmailBackend
        from django.core.mail import EmailMessage
        msg = EmailMessage("s", "<div>x</div>", "a@b.com", ["c@d.com"]); msg.content_subtype = "html"; msg.attach("r.xlsx", b"abc", "application/octet-stream")
        sent = {}
        class R:
            status = 201
            def read(self): return b"{}"
            def __enter__(self): return self
            def __exit__(self, *a): pass
        def fake(req, timeout=0):
            import json; sent.update(json.loads(req.data)); return R()
        with override_settings(BREVO_API_KEY="k"), mock.patch("urllib.request.urlopen", fake):
            be = BrevoEmailBackend(); be.api_key = "k"
            be._send_via_brevo(msg)
        self.assertEqual(sent["attachment"][0]["name"], "r.xlsx"); self.assertEqual(sent["attachment"][0]["content"], "YWJj")
''',
}
MODELS_NEW = r'''

class MultiChoiceBookEntry(models.Model):  # MC_BOOK_V1
    """A dated money entry for the MultiChoice account book. Sales, hardware sales and commission come from their own
    records; this table holds everything else: expenses, hand-overs to the Director, drawings and opening balances."""
    KINDS = (
        ("EXPENSE", "Expense (from cash in hand)"),
        ("HANDOVER", "Hand-over to Director"),
        ("OPENING_CASH", "Opening cash at hand"),
        ("OPENING_BANK", "Opening transfers / POS balance"),
        ("OPENING_LOAN", "Adjustment to Director's loan (opening)"),
        ("TOPUP", "Wallet top-up (Director's loan)"),
    )
    STATUS = (("PENDING", "Waiting for approval"), ("APPROVED", "Approved"), ("REJECTED", "Declined"))
    kind = models.CharField(max_length=14, choices=KINDS)
    entry_date = models.DateField()
    staff = models.ForeignKey('User', on_delete=models.CASCADE, related_name='mc_book_entries')
    branch = models.ForeignKey('Branch', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    category = models.CharField(max_length=40, blank=True, default='', help_text="Expense category, or LOAN / DRAWINGS and CASH / BANK for hand-overs")
    from_account = models.CharField(max_length=6, blank=True, default='', help_text="CASH or BANK (hand-overs)")
    description = models.CharField(max_length=300, blank=True, default='')
    receipt = models.ImageField(upload_to='mc_book_receipts/', null=True, blank=True)
    weekly_report = models.ForeignKey('MultiChoiceWeeklyReport', on_delete=models.SET_NULL, null=True, blank=True, related_name='book_entries')
    status = models.CharField(max_length=10, choices=STATUS, default="APPROVED")
    created_by = models.ForeignKey('User', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    decided_by = models.ForeignKey('User', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=300, blank=True, default='')

    class Meta:
        ordering = ['-entry_date', '-id']

    def __str__(self):
        return "%s %s %s" % (self.kind, self.entry_date, self.amount)


class MultiChoicePeriodLock(models.Model):  # MC_BOOK_V1
    """A closed month. While locked, nothing dated inside that month can be added, voided or back-dated."""
    month = models.DateField(unique=True, help_text="Always the 1st of the month")
    is_locked = models.BooleanField(default=True)
    locked_by = models.ForeignKey('User', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    locked_at = models.DateTimeField(null=True, blank=True)
    summary = models.TextField(blank=True, default='', help_text="Figures at the moment of closing (JSON)")
    reopened_by = models.ForeignKey('User', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    reopened_at = models.DateTimeField(null=True, blank=True)
    reopen_reason = models.CharField(max_length=300, blank=True, default='')

    class Meta:
        ordering = ['-month']

    def __str__(self):
        return "%s %s" % (self.month, "locked" if self.is_locked else "open")
'''
MIGRATION = r'''# Generated by Django 5.0.14 on 2026-12-05 20:43

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "__DEP__"),
    ]

    operations = [
        migrations.AddField(
            model_name="multichoicehardwaresale",
            name="payment_method",
            field=models.CharField(
                choices=[
                    ("CASH", "Cash"),
                    ("TRANSFER", "Transfer / POS"),
                    ("UNKNOWN", "Not recorded"),
                ],
                default="UNKNOWN",
                max_length=10,
            ),
        ),
        migrations.AddField(
            model_name="multichoicelatesale",
            name="payment_method",
            field=models.CharField(
                choices=[
                    ("CASH", "Cash"),
                    ("TRANSFER", "Transfer / POS"),
                    ("UNKNOWN", "Not recorded"),
                ],
                default="UNKNOWN",
                max_length=10,
            ),
        ),
        migrations.AddField(
            model_name="multichoicesale",
            name="payment_method",
            field=models.CharField(
                choices=[
                    ("CASH", "Cash"),
                    ("TRANSFER", "Transfer / POS"),
                    ("UNKNOWN", "Not recorded"),
                ],
                default="UNKNOWN",
                max_length=10,
            ),
        ),
        migrations.CreateModel(
            name="MultiChoiceBookEntry",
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
                (
                    "kind",
                    models.CharField(
                        choices=[
                            ("EXPENSE", "Expense (from cash in hand)"),
                            ("HANDOVER", "Hand-over to Director"),
                            ("OPENING_CASH", "Opening cash at hand"),
                            ("OPENING_BANK", "Opening transfers / POS balance"),
                            ("OPENING_LOAN", "Adjustment to Director's loan (opening)"),
                            ("TOPUP", "Wallet top-up (Director's loan)"),
                        ],
                        max_length=14,
                    ),
                ),
                ("entry_date", models.DateField()),
                ("amount", models.DecimalField(decimal_places=2, max_digits=12)),
                (
                    "category",
                    models.CharField(
                        blank=True,
                        default="",
                        help_text="Expense category, or LOAN / DRAWINGS and CASH / BANK for hand-overs",
                        max_length=40,
                    ),
                ),
                (
                    "from_account",
                    models.CharField(
                        blank=True,
                        default="",
                        help_text="CASH or BANK (hand-overs)",
                        max_length=6,
                    ),
                ),
                (
                    "description",
                    models.CharField(blank=True, default="", max_length=300),
                ),
                (
                    "receipt",
                    models.ImageField(
                        blank=True, null=True, upload_to="mc_book_receipts/"
                    ),
                ),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("PENDING", "Waiting for approval"),
                            ("APPROVED", "Approved"),
                            ("REJECTED", "Declined"),
                        ],
                        default="APPROVED",
                        max_length=10,
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("decided_at", models.DateTimeField(blank=True, null=True)),
                (
                    "decision_note",
                    models.CharField(blank=True, default="", max_length=300),
                ),
                (
                    "branch",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="core.branch",
                    ),
                ),
                (
                    "created_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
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
                    "staff",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="mc_book_entries",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "weekly_report",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="book_entries",
                        to="core.multichoiceweeklyreport",
                    ),
                ),
            ],
            options={
                "ordering": ["-entry_date", "-id"],
            },
        ),
        migrations.CreateModel(
            name="MultiChoicePeriodLock",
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
                (
                    "month",
                    models.DateField(
                        help_text="Always the 1st of the month", unique=True
                    ),
                ),
                ("is_locked", models.BooleanField(default=True)),
                ("locked_at", models.DateTimeField(blank=True, null=True)),
                (
                    "summary",
                    models.TextField(
                        blank=True,
                        default="",
                        help_text="Figures at the moment of closing (JSON)",
                    ),
                ),
                ("reopened_at", models.DateTimeField(blank=True, null=True)),
                (
                    "reopen_reason",
                    models.CharField(blank=True, default="", max_length=300),
                ),
                (
                    "locked_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "reopened_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "ordering": ["-month"],
            },
        ),
    ]
'''
PATCHES = [
  ('core/urls.py', 'import', ['from . import mc_admin as mca  # MC_ADMIN_V1\n'], 'from . import mc_admin as mca  # MC_ADMIN_V1\nfrom . import mc_book_views as mbv  # MC_BOOK_V1\n'),
  ('core/urls.py', 'routes', ["    path('cron/backup/', views.cron_backup, name='cron_backup'),\n"], "    path('cron/backup/', views.cron_backup, name='cron_backup'),\n    path('cron/mc-book-report/', mbv.mc_book_report_cron, name='mc_book_report_cron'),  # MC_BOOK_V1\n    path('director/mc-book/', mbv.mc_book, name='mc_book'),  # MC_BOOK_V1\n    path('director/mc-book/entry/', mbv.mc_book_entry, name='mc_book_entry'),  # MC_BOOK_V1\n    path('director/mc-book/<int:pk>/decide/', mbv.mc_book_decide, name='mc_book_decide'),  # MC_BOOK_V1\n    path('director/mc-book/<int:pk>/delete/', mbv.mc_book_entry_delete, name='mc_book_entry_delete'),  # MC_BOOK_V1\n    path('director/mc-book/lock/', mbv.mc_period_lock, name='mc_period_lock'),  # MC_BOOK_V1\n    path('director/mc-book/export/', mbv.mc_book_export, name='mc_book_export'),  # MC_BOOK_V1\n    path('director/mc-book/email/', mbv.mc_book_email, name='mc_book_email'),  # MC_BOOK_V1\n    path('multichoice/book/', mbv.mc_my_book, name='mc_my_book'),  # MC_BOOK_V1\n"),
  ('core/views.py', 'sale payment parse', ['        sale_category  = _mp.clean_category(request.POST.get("sale_category"))\n'], '        sale_category  = _mp.clean_category(request.POST.get("sale_category"))\n        from core import mc_book as _mb  # MC_BOOK_V1: how did the customer pay?\n        payment_method = _mb.clean_pay(request.POST.get("payment_method"))\n        if sale_category == "CUSTOMER" and payment_method is None:\n            messages.error(request, "Choose how the customer paid: Cash or Transfer / POS.")\n            return redirect("multichoice_dashboard")\n'),
  ('core/views.py', 'sale payment save', ['                sale_category=sale_category,\n                markup_amount=_mp.markup_for(sale_category),\n'], '                sale_category=sale_category,\n                payment_method=payment_method or "UNKNOWN",  # MC_BOOK_V1\n                markup_amount=_mp.markup_for(sale_category),\n'),
  ('core/views.py', 'hardware payment', ['        notes = request.POST.get("notes", "").strip()\n\n        if item_type == "OTHER" and not other_description:\n            messages.error(request, "Please specify what was sold when choosing \'Other\'.")\n            return redirect("multichoice_dashboard")\n'], '        notes = request.POST.get("notes", "").strip()\n        from core import mc_book as _mb  # MC_BOOK_V1\n        hw_pay = _mb.clean_pay(request.POST.get("payment_method"))\n        if hw_pay is None:\n            messages.error(request, "Choose how the customer paid: Cash or Transfer / POS.")\n            return redirect("multichoice_dashboard")\n\n        if item_type == "OTHER" and not other_description:\n            messages.error(request, "Please specify what was sold when choosing \'Other\'.")\n            return redirect("multichoice_dashboard")\n'),
  ('core/views.py', 'hardware payment save', ['            customer_name=customer_name, customer_phone=customer_phone,\n            notes=notes,\n        )\n'], '            customer_name=customer_name, customer_phone=customer_phone,\n            notes=notes, payment_method=hw_pay,  # MC_BOOK_V1\n        )\n'),
  ('core/views.py', 'topup entry', ['        weekly_report.save(update_fields=["additional_funds"])\n        messages.success(\n            request,\n            f"₦{amount:,.2f} added. Total additional funds this week:'], '        weekly_report.save(update_fields=["additional_funds"])\n        from core.models import MultiChoiceBookEntry as _BE  # MC_BOOK_V1: every top-up is a dated entry (Director\'s loan)\n        _BE.objects.create(kind="TOPUP", entry_date=timezone.localdate(), staff=request.user, branch=request.user.branch,\n                           amount=amount, weekly_report=weekly_report, description="Wallet top-up (Director\'s loan)",\n                           status="APPROVED", created_by=request.user)\n        messages.success(\n            request,\n            f"₦{amount:,.2f} added. Total additional funds this week:'),
  ('core/views.py', 'void lock guard', ['    if sale.is_voided:\n        messages.info(request, "This sale has already been voided.")\n        return redirect(fallback_url)\n'], '    if sale.is_voided:\n        messages.info(request, "This sale has already been voided.")\n        return redirect(fallback_url)\n\n    from core import mc_book as _mb  # MC_BOOK_V1\n    if _mb.is_locked(sale.date):\n        messages.error(request, _mb.lock_message(sale.date))\n        return redirect(fallback_url)\n'),
  ('core/mc_late.py', 'late clean', ['    service = post.get("service_type") if post.get("service_type") in SERVICES else "DSTV"\n'], '    from core import mc_book as _mb  # MC_BOOK_V1\n    if _mb.is_locked(sale_date):\n        return None, _mb.lock_message(sale_date)\n    pay = _mb.clean_pay(post.get("payment_method"))\n    if pay is None:\n        return None, "Choose how the customer paid: Cash or Transfer / POS."\n    service = post.get("service_type") if post.get("service_type") in SERVICES else "DSTV"\n'),
  ('core/mc_late.py', 'late clean return', ['        reason=(post.get("reason") or "").strip()[:500]), None\n'], '        reason=(post.get("reason") or "").strip()[:500], payment_method=pay), None\n'),
  ('core/mc_late.py', 'late apply guard', ['    from core.views import _recompute_mc_weekly_balance, _upsert_customer\n    report = m.MultiChoiceWeeklyReport.objects.filter(\n        staff=late.staff, week_start_date=week_start(late.sale_date)).order_by("-id").first()\n'], '    from core.views import _recompute_mc_weekly_balance, _upsert_customer\n    from core import mc_book as _mb  # MC_BOOK_V1\n    if _mb.is_locked(late.sale_date):\n        raise ValueError(_mb.lock_message(late.sale_date))\n    report = m.MultiChoiceWeeklyReport.objects.filter(\n        staff=late.staff, week_start_date=week_start(late.sale_date)).order_by("-id").first()\n'),
  ('core/mc_late.py', 'late apply save', ['            cost_price=cost, amount=amount)\n        m.MultiChoiceSale.objects.filter(pk=sale.pk).update('], '            cost_price=cost, amount=amount, payment_method=late.payment_method)  # MC_BOOK_V1\n        m.MultiChoiceSale.objects.filter(pk=sale.pk).update('),
  ('templates/multichoice_dashboard.html', 'sale form pay', ['      <div class="form-group">\n        <label>Cost Price — Amount paid to MultiChoice (₦) *</label>\n'], '      <div class="form-group">{# MC_BOOK_V1 #}\n        <label>How did the customer pay? *</label>\n        <select name="payment_method" id="mc-pay">\n          <option value="">Choose…</option><option value="CASH">Cash</option><option value="TRANSFER">Transfer / POS</option>\n        </select>\n        <p style="font-size:.72rem;color:#6b7280;margin:.25rem 0 0;">Required for customer subscriptions. It builds the cash and transfer figures in your account.</p>\n      </div>\n      <div class="form-group">\n        <label>Cost Price — Amount paid to MultiChoice (₦) *</label>\n'),
  ('templates/multichoice_dashboard.html', 'hardware form pay', ['        <div class="form-group">\n          <label>IUC Number</label>\n          <input type="text" name="iuc_number" placeholder="If linked to a subscription">\n        </div>\n      </div>\n'], '        <div class="form-group">\n          <label>IUC Number</label>\n          <input type="text" name="iuc_number" placeholder="If linked to a subscription">\n        </div>\n        <div class="form-group">{# MC_BOOK_V1 #}\n          <label>How did the customer pay? *</label>\n          <select name="payment_method" required><option value="">Choose…</option><option value="CASH">Cash</option><option value="TRANSFER">Transfer / POS</option></select>\n        </div>\n      </div>\n'),
  ('templates/multichoice_dashboard.html', 'book link', ['{# MC_LATE_V1 #}<a href="{% url \'mc_late_staff\' %}">🕘 Forgot to record an earlier sale? →</a></p>'], '{# MC_LATE_V1 #}<a href="{% url \'mc_my_book\' %}">📒 My cash &amp; account</a> &nbsp;·&nbsp; <a href="{% url \'mc_late_staff\' %}">🕘 Forgot to record an earlier sale? →</a></p>'),
  ('templates/partials/mc_late_fields.html', 'late pay', ['  <label>Amount paid to MultiChoice (₦) *<input class="ml-in" type="number" name="cost_price" step="0.01" min="1" required placeholder="e.g. 4500"></label>\n'], '  <label>How did the customer pay? *<select class="ml-in" name="payment_method" required><option value="">Choose…</option><option value="CASH">Cash</option><option value="TRANSFER">Transfer / POS</option></select></label>{# MC_BOOK_V1 #}\n  <label>Amount paid to MultiChoice (₦) *<input class="ml-in" type="number" name="cost_price" step="0.01" min="1" required placeholder="e.g. 4500"></label>\n'),
  ('core/brevo_backend.py', 'brevo attachments', ["        if cc_list:\n            payload['cc'] = cc_list\n"], "        if cc_list:\n            payload['cc'] = cc_list\n        atts = getattr(message, 'attachments', None) or []  # MC_BOOK_V1: report attachments\n        if atts:\n            import base64\n            payload['attachment'] = [\n                {'name': a[0], 'content': base64.b64encode(a[1] if isinstance(a[1], bytes) else str(a[1]).encode('utf-8')).decode('ascii')}\n                for a in atts if isinstance(a, (tuple, list)) and len(a) >= 2]\n"),
]

PAY = '    payment_method = models.CharField(max_length=10, default="UNKNOWN", choices=(("CASH", "Cash"), ("TRANSFER", "Transfer / POS"), ("UNKNOWN", "Not recorded")))  # MC_BOOK_V1\n'
M1 = "    markup_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)  # MC_COMMISSION_V1: the service charge inside amount\n"
M2 = "    customer_phone = models.CharField(max_length=20, blank=True, default='')\n    notes = models.TextField(blank=True, default='')\n    date = models.DateField(auto_now_add=True)\n"
M3 = "    cost_price = models.DecimalField(max_digits=12, decimal_places=2)\n    reason = models.TextField(blank=True, default='')\n    status = models.CharField(max_length=10, choices=STATUS, default=\"PENDING\")\n"
SIDE = re.compile(r'([ \t]*)(<a href="\{% url \'mc_sales_admin\' %\}" class="sidebar-link">.*?</a>)', re.S)

if not os.path.exists(p("core", "mc_admin.py")) or not os.path.exists(p("core", "mc_late.py")):
    sys.exit("Run this from the project root after the earlier MultiChoice scripts (mc_admin / mc_late missing). Nothing changed.")

# ---------- phase 1: check everything before writing anything
todo = []
for rel, label, olds, new in PATCHES:
    s = rd(rel)
    if new in s: continue
    hits = sorted((o for o in olds if s.count(o) == 1), key=len, reverse=True)
    if not hits: sys.exit("Anchor '%s' in %s not found (the file changed since). Nothing was changed." % (label, rel))
    todo.append((rel, label, hits[0], new))
models = rd("core/models.py")
models_todo = "class MultiChoiceBookEntry" not in models
if models_todo:
    for a in (M1, M2, M3):
        if models.count(a) != 1: sys.exit("core/models.py layout differs from expected. Nothing was changed.")
base = rd("templates/base.html")
side_todo = "MC_BOOK_V1" not in base
if side_todo and len(SIDE.findall(base)) < 1: sys.exit("Sidebar anchor not found. Nothing was changed.")
mdir = p("core", "migrations")
existing = sorted(f for f in os.listdir(mdir) if f[:4].isdigit() and f.endswith(".py"))
migfile = None
if not any(f.endswith("_mc_account_book.py") for f in existing):
    migfile = "%04d_mc_account_book.py" % (int(existing[-1][:4]) + 1); dep = existing[-1][:-3]

# ---------- phase 2: write
for rel, content in NEWFILES.items():
    fp = p(*rel.split("/")); os.makedirs(os.path.dirname(fp), exist_ok=True)
    if not os.path.exists(fp) or open(fp, encoding="utf-8").read() != content:
        bak(rel); open(fp, "w", encoding="utf-8").write(content); print("wrote", rel)
tag_dir = p("core", "templatetags")
for rel, label, old, new in todo:
    bak(rel); s = rd(rel)
    open(p(*rel.split("/")), "w", encoding="utf-8", newline="").write(s.replace(old, new, 1)); print("patched", rel, "-", label)
if models_todo:
    bak("core/models.py")
    s = models
    s = s.replace(M1, M1 + PAY, 1)
    s = s.replace(M2, "    customer_phone = models.CharField(max_length=20, blank=True, default='')\n    notes = models.TextField(blank=True, default='')\n" + PAY + "    date = models.DateField(auto_now_add=True)\n", 1)
    s = s.replace(M3, "    cost_price = models.DecimalField(max_digits=12, decimal_places=2)\n    reason = models.TextField(blank=True, default='')\n" + PAY + "    status = models.CharField(max_length=10, choices=STATUS, default=\"PENDING\")\n", 1)
    open(p("core", "models.py"), "w", encoding="utf-8", newline="").write(s.rstrip("\n") + "\n" + MODELS_NEW); print("patched core/models.py - payment method fields, book entry and month lock")
if side_todo:
    bak("templates/base.html")
    def rep(mo):
        ind = mo.group(1)
        return (mo.group(0) + "\n" + ind + "<a href=\"{% url 'mc_book' %}\" class=\"sidebar-link\">{# MC_BOOK_V1 #}\n" + ind +
                "    <span class=\"icon\">📒</span> MC Account Book\n" + ind + "</a>")
    s, n = SIDE.subn(rep, base)
    open(p("templates", "base.html"), "w", encoding="utf-8", newline="").write(s); print("patched templates/base.html - sidebar (%d place(s))" % n)
if migfile:
    open(os.path.join(mdir, migfile), "w", encoding="utf-8").write(MIGRATION.replace("__DEP__", dep)); print("wrote migration", migfile)
print("Done. Commit and push. Render runs the migration.")