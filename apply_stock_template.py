#!/usr/bin/env python3
"""STOCK_TEMPLATE_V1. Run from the project root:  python apply_stock_template.py
1) Adds a 'Download Excel template' link on the Retail, Manager and Director/Sub Director bulk-upload pages.
   The template has the headings filled in, a 'Read me first' sheet, an Example sheet and a category dropdown from your own categories.
2) The three bulk uploads now accept .xlsx (the filled template) as well as .csv.
3) Adds openpyxl to requirements.txt (Render installs it on deploy). No migration. Safe to run twice. Backups: *.bak
"""
import os, re, sys, shutil
ROOT = os.getcwd()
def p(*a): return os.path.join(ROOT, *a)
def rd(rel): return open(p(*rel.split("/")), encoding="utf-8", newline="").read()
def wr(rel, s):
    fp = p(*rel.split("/"))
    if not os.path.exists(fp + ".bak"): shutil.copy(fp, fp + ".bak")
    open(fp, "w", encoding="utf-8", newline="").write(s)

MODULE = r'''"""STOCK_TEMPLATE_V1: downloadable Excel template for bulk stock upload, and a reader that accepts .xlsx or .csv."""
import csv
import io

from django.contrib.auth.decorators import login_required
from django.http import HttpResponse

HEADERS = ["model_name", "product_name", "category", "subcategory", "quantity", "cost_price", "selling_price", "imei_serial", "description"]
NOTES = {
    "model_name": "REQUIRED. Exact model, e.g. iPhone 15 Pro. Same name = same product (it is never duplicated).",
    "product_name": "Optional. Display name. Leave blank to use model_name.",
    "category": "Pick from the list. A new name creates a new category. Blank = General.",
    "subcategory": "e.g. Smartphones, Cables, Chargers. Blank = General.",
    "quantity": "REQUIRED. Whole number of units, e.g. 5.",
    "cost_price": "What you paid, per unit, numbers only (no N or commas). Staff may leave blank.",
    "selling_price": "Selling price per unit, numbers only (no N or commas).",
    "imei_serial": "Optional. Only for a single-unit item (one phone). Leave blank for bulk items.",
    "description": "Optional. Colour, storage, notes.",
}


def _norm(h):
    return str(h or "").strip().lower().replace(" ", "_")


def _cell(v):
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


def read_upload_rows(f):
    """Return a list of dicts (header -> text) from an uploaded .csv or .xlsx. Blank rows are skipped."""
    name = (f.name or "").lower()
    data = f.read()
    rows = []
    if name.endswith(".xlsx"):
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        ws = wb["Stock"] if "Stock" in wb.sheetnames else wb.worksheets[0]
        it = ws.iter_rows(values_only=True)
        head = [_norm(h) for h in next(it, [])]
        for r in it:
            d = {head[i]: _cell(r[i]) for i in range(min(len(head), len(r))) if head[i]}
            if any(d.values()):
                rows.append(d)
        return rows
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1252")
    for r in csv.DictReader(text.splitlines()):
        d = {_norm(k): (v or "").strip() for k, v in r.items() if k}
        if any(d.values()):
            rows.append(d)
    return rows


@login_required
def stock_upload_template(request):
    import openpyxl
    from openpyxl.comments import Comment
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation
    from core.models import RetailCategory, RetailSubCategory

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Stock"
    ws.append(HEADERS)
    head_fill = PatternFill("solid", fgColor="004F9F")
    for i, h in enumerate(HEADERS, start=1):
        c = ws.cell(row=1, column=i)
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = head_fill
        c.alignment = Alignment(horizontal="center")
        c.comment = Comment(NOTES[h], "GPSL")
        ws.column_dimensions[c.column_letter].width = 18 if h not in ("description", "product_name") else 28
    ws.freeze_panes = "A2"
    for col in "EFG":
        for r in range(2, 501):
            ws["%s%d" % (col, r)].number_format = "0"
    for r in range(2, 501):
        ws["H%d" % r].number_format = "@"   # keep IMEI as text so Excel does not mangle it

    cats = sorted(set(RetailCategory.objects.values_list("name", flat=True))) or ["Phones", "Accessories"]
    cs = wb.create_sheet("Categories")
    cs.append(["category", "subcategory (for reference)"])
    for c in cs[1]:
        c.font = Font(bold=True)
    for cat in cats:
        cs.append([cat])
    for sub in RetailSubCategory.objects.select_related("category").order_by("category__name", "name"):
        cs.append([sub.category.name, sub.name])
    cs.column_dimensions["A"].width = 26
    cs.column_dimensions["B"].width = 30
    dv = DataValidation(type="list", formula1="=Categories!$A$2:$A$%d" % (len(cats) + 1), allow_blank=True, showErrorMessage=False)
    ws.add_data_validation(dv)
    dv.add("C2:C500")

    ex = wb.create_sheet("Example")
    ex.append(HEADERS)
    for c in ex[1]:
        c.font = Font(bold=True)
    ex.append(["iPhone 15 Pro", "iPhone 15 Pro 256GB", "Phones", "Smartphones", 5, 600000, 850000, "", "Natural Titanium"])
    ex.append(["Type-C Cable", "", "Accessories", "Cables", 20, 1200, 2500, "", ""])
    ex.append(["Tecno Spark 20", "", "Phones", "Android", 1, 95000, 125000, "356938035643809", "Single unit with IMEI"])
    for col, w in zip("ABCDEFGHI", (20, 26, 14, 14, 10, 12, 14, 20, 24)):
        ex.column_dimensions[col].width = w

    rules = wb.create_sheet("Read me first", 0)
    for line in [
        "GPSL bulk stock upload: how to fill the sheet",
        "",
        "1. Type your stock in the 'Stock' sheet, one product per row, starting on row 2. Do NOT change or delete the headings in row 1.",
        "2. Only model_name and quantity are required. Everything else can be blank.",
        "3. Numbers only for quantity and prices: 850000, not N850,000.",
        "4. category: pick from the dropdown so spellings stay consistent (Phones, not phone / PHONES).",
        "5. imei_serial is for a single phone only. Leave it blank for items you hold in quantity.",
        "6. One row per product. If the same model appears twice, both rows are added to stock.",
        "7. Delete nothing but your own rows. Do not leave sample rows in the 'Stock' sheet (the 'Example' sheet is only for looking at).",
        "8. Save as .xlsx and upload it on the Bulk Upload page. (.csv also works.) Maximum 5 MB.",
        "9. Uploaded stock goes for approval (manager or Director) before it counts, unless you are the Director.",
    ]:
        rules.append([line])
    rules["A1"].font = Font(bold=True, size=14, color="004F9F")
    rules.column_dimensions["A"].width = 130

    buf = io.BytesIO()
    wb.save(buf)
    resp = HttpResponse(buf.getvalue(), content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    resp["Content-Disposition"] = 'attachment; filename="GPSL_Stock_Upload_Template.xlsx"'
    return resp
'''

LINK = ('<a href="{% url \'stock_upload_template\' %}" class="btn-sm btn-outline" style="display:inline-block;margin:.2rem 0 .6rem;">⬇️ Download Excel template</a>'
        '<p style="font-size:.75rem;color:#6b7280;margin:0 0 .8rem;">Fill it in Excel, then upload the .xlsx file below (.csv also works).</p>{# STOCK_TEMPLATE_V1 #}\n')
TPL = [
 ("templates/retail_dashboard.html",
  'catalog and stock quantity.</p>\n', 'catalog and stock quantity.</p>\n      ' + LINK),
 ("templates/manager_dashboard.html",
  '<p class="card-title">📂 Bulk Upload Stock to Branch Safe</p>\n', '<p class="card-title">📂 Bulk Upload Stock to Branch Safe</p>\n      ' + LINK),
 ("templates/director/director_safe.html",
  '<p class="card-title">📂 Bulk Upload via CSV</p>\n', '<p class="card-title">📂 Bulk Upload via CSV</p>\n    ' + LINK),
]
VIEWS = ["upload_retail_csv", "upload_manager_csv", "upload_director_csv"]
CHK_OLD = 'if not csv_file.name.endswith(".csv"):\n            messages.error(request, "Please upload a .csv file only.")'
CHK_NEW = 'if not csv_file.name.lower().endswith((".csv", ".xlsx")):  # STOCK_TEMPLATE_V1\n            messages.error(request, "Please upload the Excel template (.xlsx) or a .csv file.")'
RD_OLD = 'decoded = csv_file.read().decode("utf-8").splitlines()\n            reader = csv.DictReader(decoded)'
RD_NEW = 'from core.stock_template import read_upload_rows\n            reader = read_upload_rows(csv_file)'

if not os.path.exists(p("core", "stock_approvals.py")):
    sys.exit("Run this from the project root. Nothing changed.")

views = rd("core/views.py")
todo_views = views
for fn in VIEWS:
    m = re.search(r"\ndef %s\(request\):.*?(?=\n@|\ndef |\Z)" % fn, todo_views, re.S)
    if not m: sys.exit("Could not find %s. Nothing changed." % fn)
    seg = m.group(0)
    if "STOCK_TEMPLATE_V1" in seg: continue
    if seg.count(CHK_OLD) != 1 or seg.count(RD_OLD) != 1:
        sys.exit("%s has a different layout than expected. Nothing changed." % fn)
    todo_views = todo_views.replace(seg, seg.replace(CHK_OLD, CHK_NEW).replace(RD_OLD, RD_NEW), 1)

urls = rd("core/urls.py")
URL_LINE = "    path('stock-upload-template/', stock_template.stock_upload_template, name='stock_upload_template'),  # STOCK_TEMPLATE_V1\n"
IMP = "from . import stock_template  # STOCK_TEMPLATE_V1\n"
anchor = "    path('upload-stock-csv/', views.upload_stock_csv, name='upload_stock_csv'),\n"
if "STOCK_TEMPLATE_V1" not in urls:
    if urls.count(anchor) != 1: sys.exit("urls.py anchor not found. Nothing changed.")
    first_from = re.search(r"^from \. import .*\n", urls, re.M)
    if not first_from: sys.exit("urls.py import anchor not found. Nothing changed.")

tpl_new = {}
for rel, old, new in TPL:
    s = rd(rel)
    if "STOCK_TEMPLATE_V1" in s: continue
    if s.count(old) != 1: sys.exit("Anchor not found once in %s. Nothing changed." % rel)
    s = s.replace(old, new, 1)
    if s.count('name="csv_file" accept=".csv" required') != 1: sys.exit("file input not found in %s. Nothing changed." % rel)
    tpl_new[rel] = s.replace('name="csv_file" accept=".csv" required', 'name="csv_file" accept=".csv,.xlsx" required')

# ---- all checks passed: write ----
fp = p("core", "stock_template.py")
if not os.path.exists(fp) or open(fp, encoding="utf-8").read() != MODULE:
    open(fp, "w", encoding="utf-8").write(MODULE); print("wrote core/stock_template.py")
if todo_views != views: wr("core/views.py", todo_views); print("patched core/views.py (3 uploads accept .xlsx)")
if "STOCK_TEMPLATE_V1" not in urls:
    urls = urls.replace(anchor, anchor + URL_LINE, 1)
    first_from = re.search(r"^from \. import .*\n", urls, re.M)
    urls = urls[:first_from.end()] + IMP + urls[first_from.end():]
    wr("core/urls.py", urls); print("patched core/urls.py")
for rel, s in tpl_new.items(): wr(rel, s); print("patched", rel)
req = rd("requirements.txt")
if "openpyxl" not in req.lower():
    wr("requirements.txt", req.rstrip("\n") + "\nopenpyxl==3.1.5\n"); print("added openpyxl to requirements.txt")
print("Done. Commit and push. After the deploy, the template link is on the bulk upload pages.")