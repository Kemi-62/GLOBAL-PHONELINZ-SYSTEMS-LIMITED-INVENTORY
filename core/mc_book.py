"""MC_BOOK_V1: the MultiChoice account book.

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
