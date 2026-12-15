"""
Admin report: how many plate images each assayer has captured, by commodity.

A pivot of Submission counts (one submission = one plate image) with assayers
as rows and commodities as columns, plus row/column totals. Optional ?days=N
window (by capture date) and a ?format=csv download. Kept in its own module so
it does not touch dashboard/views.py.
"""
import csv
from datetime import timedelta

from django.contrib.auth.decorators import login_required
from django.db.models import Count
from django.http import HttpResponse
from django.shortcuts import render
from django.utils import timezone

from accounts.permissions import role_required, is_admin
from annotation.models import Submission


def _pivot(date_from=None):
    qs = Submission.objects.all()
    if date_from is not None:
        qs = qs.filter(created_at__date__gte=date_from)

    agg = (qs.values(
                "assayer__id", "assayer__username",
                "assayer__first_name", "assayer__last_name",
                "commodity__code", "commodity__name")
             .annotate(n=Count("id")))

    assayers = {}          # id → {"name", "total", "by": {code: n}}
    commodities = {}       # code → name
    for r in agg:
        aid = r["assayer__id"]
        name = (f'{r["assayer__first_name"] or ""} {r["assayer__last_name"] or ""}'.strip()
                or r["assayer__username"] or "—")
        code = r["commodity__code"]
        commodities[code] = r["commodity__name"]
        a = assayers.setdefault(aid, {"name": name, "total": 0, "by": {}})
        a["by"][code] = a["by"].get(code, 0) + r["n"]
        a["total"] += r["n"]

    commodity_cols = [{"code": c, "name": commodities[c]} for c in sorted(commodities)]
    rows = []
    col_totals = {c["code"]: 0 for c in commodity_cols}
    for a in sorted(assayers.values(), key=lambda x: (-x["total"], x["name"].lower())):
        cells = []
        for c in commodity_cols:
            v = a["by"].get(c["code"], 0)
            col_totals[c["code"]] += v
            cells.append(v)
        rows.append({"name": a["name"], "cells": cells, "total": a["total"]})
    grand_total = sum(col_totals.values())
    return commodity_cols, rows, col_totals, grand_total


@login_required
@role_required(is_admin)
def assayer_report(request):
    date_from = None
    days = request.GET.get("days")
    if days:
        try:
            date_from = timezone.localdate() - timedelta(days=max(1, int(days)) - 1)
        except (TypeError, ValueError):
            date_from = None

    commodity_cols, rows, col_totals, grand_total = _pivot(date_from)

    if request.GET.get("format") == "csv":
        resp = HttpResponse(content_type="text/csv")
        tag = f"_last{days}d" if date_from else ""
        resp["Content-Disposition"] = f'attachment; filename="assayer_image_report{tag}.csv"'
        w = csv.writer(resp)
        w.writerow(["Assayer"] + [c["name"] for c in commodity_cols] + ["Total"])
        for r in rows:
            w.writerow([r["name"]] + r["cells"] + [r["total"]])
        w.writerow(["TOTAL"] + [col_totals[c["code"]] for c in commodity_cols] + [grand_total])
        return resp

    return render(request, "dashboard/assayer_report.html", {
        "commodity_cols": commodity_cols,
        "rows": rows,
        "col_totals": [col_totals[c["code"]] for c in commodity_cols],
        "grand_total": grand_total,
        "days": days or "",
    })
