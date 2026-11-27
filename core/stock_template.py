"""STOCK_TEMPLATE_V1: downloadable Excel template for bulk stock upload, and a reader that accepts .xlsx or .csv."""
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
