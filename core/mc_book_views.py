"""MC_BOOK_V1 views: the account book page, entries, month lock, Excel export, email and cron."""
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
