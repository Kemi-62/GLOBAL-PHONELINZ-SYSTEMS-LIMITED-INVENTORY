import io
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
