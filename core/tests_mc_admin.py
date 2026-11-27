from datetime import timedelta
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

    def test_tally_shows_every_week_with_rebuild(self):
        self.client.force_login(self.d)
        r = self.client.get(reverse("mc_sales_admin"))
        self.assertEqual(len(r.context["tally"]), 1)
        self.assertTrue(r.context["tally"][0]["ok"])
        self.assertContains(r, "Tallies")
        self.assertContains(r, "mc-rebuild/%d/" % self.w.id)
