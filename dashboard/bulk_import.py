"""
Admin bulk image import.

An admin uploads a .zip of plate photographs for one commodity. Each image
becomes a Submission; segmentation runs in the background to detect grain
polygons. The admin then types, per image, the single class on the plate, the
total count, and the weight. Every detected grain is labeled that class, the
weight/count are stored as the training ground truth, and the sample is marked
export-ready (QC-approved) so it flows straight into the COCO dataset export.

Everything here lives in its own module so it does not touch dashboard/views.py.
"""
import io
import os
import threading
import uuid
import zipfile
from decimal import Decimal, InvalidOperation

import cv2
import numpy as np
from PIL import Image

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.files.base import ContentFile
from django.db import connection, transaction
from django.http import HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from accounts.permissions import role_required, is_admin
from core.models import AuditLog, AuditAction, Commodity, Mandi
from annotation.models import (
    Submission, Particle, SubmissionStatus, SegmentationStatus,
    ParticleLabel, ParticleOrigin, CaptureMode,
)
from ml import segmentation

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}
BULK_SOURCE = "bulk_import"


def _bulk_mandi():
    """A single synthetic mandi that owns all bulk-imported samples."""
    m, _ = Mandi.objects.get_or_create(
        name="Bulk Import",
        defaults={"district": "—", "state": "—", "active": False},
    )
    return m


def _next_sample_number(user):
    last = (Submission.objects.filter(assayer=user)
            .order_by("-sample_number").values_list("sample_number", flat=True).first())
    return (last or 0) + 1


# ── Background segmentation for a whole batch ──────────────────────
def _run_bulk_batch(items):
    """
    items: list of (submission_id, raw_bytes). Segment each sequentially and
    persist the crop + detected particles (left UNLABELED — the admin assigns
    the class in step 2). Runs in a daemon thread so the upload returns at once.
    """
    try:
        for sub_id, raw in items:
            try:
                sub = Submission.objects.select_related("commodity").get(pk=sub_id)
                pil = Image.open(io.BytesIO(raw)).convert("RGB")
                bgr = cv2.cvtColor(np.array(pil), cv2.COLOR_RGB2BGR)
                # Bulk photos are full scenes (plate + background), so let the
                # pipeline detect the blue rim and crop — pre_cropped=False.
                result = segmentation.segment_image(bgr, sub.commodity, pre_cropped=False)

                crop_rgb = cv2.cvtColor(result["crop_bgr"], cv2.COLOR_BGR2RGB)
                buf = io.BytesIO()
                Image.fromarray(crop_rgb).save(buf, format="JPEG", quality=95)

                with transaction.atomic():
                    sub.crop_image.save(f"{sub.short_id}_crop.jpg",
                                        ContentFile(buf.getvalue()), save=False)
                    sub.capture_quality_scores = {
                        **(sub.capture_quality_scores or {}),
                        "plate": result["plate"],
                        "crop_size": result["crop_size"],
                        "engine": result["engine"],
                        "remote_error": result.get("remote_error"),
                        "scale": result.get("scale", {}),
                    }
                    sub.segmentation_status = SegmentationStatus.DONE
                    sub.segmentation_error = ""
                    sub.save()
                    sub.particles.all().delete()
                    for idx, p in enumerate(result["particles"], start=1):
                        Particle.objects.create(
                            submission=sub, particle_id=idx,
                            label=ParticleLabel.UNLABELED,
                            polygon=p["polygon"], features=p["features"],
                            origin=ParticleOrigin.AUTO,
                            flagged_by_seg=p["flagged_by_seg"],
                        )
            except Exception as exc:  # noqa: BLE001 — record and move on
                Submission.objects.filter(pk=sub_id).update(
                    segmentation_status=SegmentationStatus.FAILED,
                    segmentation_error=f"{type(exc).__name__}: {exc}"[:300])
    finally:
        connection.close()


# ── Step 1: upload a zip ───────────────────────────────────────────
@login_required
@role_required(is_admin)
def bulk_import(request):
    commodities = Commodity.objects.filter(active=True).order_by("name")
    if request.method != "POST":
        return render(request, "dashboard/bulk_import.html", {"commodities": commodities})

    code = request.POST.get("commodity")
    commodity = Commodity.objects.filter(code=code).first()
    zf = request.FILES.get("zipfile")
    if not commodity:
        messages.error(request, "Choose a commodity.")
        return redirect("dashboard:bulk_import")
    if not zf:
        messages.error(request, "Attach a .zip of images.")
        return redirect("dashboard:bulk_import")

    try:
        archive = zipfile.ZipFile(zf)
    except zipfile.BadZipFile:
        messages.error(request, "That file is not a valid .zip.")
        return redirect("dashboard:bulk_import")

    batch_id = uuid.uuid4().hex
    mandi = _bulk_mandi()
    mandi.commodities.add(commodity)
    items, n = [], _next_sample_number(request.user)
    created = 0

    for info in archive.infolist():
        if info.is_dir():
            continue
        name = os.path.basename(info.filename)
        if not name or name.startswith("."):
            continue
        if os.path.splitext(name)[1].lower() not in IMAGE_EXTS:
            continue
        raw = archive.read(info)
        if not raw:
            continue
        sub = Submission.objects.create(
            sample_number=n, assayer=request.user, commodity=commodity,
            mandi=mandi, status=SubmissionStatus.DRAFT,
            capture_mode=CaptureMode.MANUAL,
            segmentation_status=SegmentationStatus.PROCESSING,
            capture_quality_scores={"source": BULK_SOURCE, "batch_id": batch_id,
                                    "original_filename": name},
        )
        sub.raw_image.save(f"{sub.short_id}.jpg", ContentFile(raw), save=False)
        sub.save()
        items.append((str(sub.id), raw))
        n += 1
        created += 1

    if not created:
        messages.error(request, "No images found in that zip (jpg/png/webp/bmp/tiff).")
        return redirect("dashboard:bulk_import")

    threading.Thread(target=_run_bulk_batch, args=(items,), daemon=True).start()
    AuditLog.record(user=request.user, action=AuditAction.EXPORT,
                    entity_type="bulk_import", entity_id=batch_id,
                    payload={"commodity": commodity.code, "images": created})
    messages.success(request, f"Uploaded {created} image(s). Detecting grains…")
    return redirect("dashboard:bulk_batch", batch_id=batch_id)


def _batch_qs(batch_id):
    return (Submission.objects.filter(capture_quality_scores__batch_id=batch_id)
            .select_related("commodity").order_by("sample_number"))


# ── Step 2: review + assign class/count/weight ─────────────────────
@login_required
@role_required(is_admin)
def bulk_batch(request, batch_id):
    subs = list(_batch_qs(batch_id))
    if not subs:
        messages.error(request, "That import batch was not found.")
        return redirect("dashboard:bulk_import")
    commodity = subs[0].commodity
    rows = [{
        "sub": s,
        "detected": s.particle_count,
        "ready": s.segmentation_status == SegmentationStatus.DONE,
        "failed": s.segmentation_status == SegmentationStatus.FAILED,
        "saved": s.status == SubmissionStatus.QC_APPROVED,
        "scores": s.capture_quality_scores or {},
    } for s in subs]
    return render(request, "dashboard/bulk_batch.html", {
        "batch_id": batch_id, "commodity": commodity, "rows": rows,
        "classes": commodity.annotation_classes(),
    })


@login_required
@role_required(is_admin)
def bulk_batch_status(request, batch_id):
    subs = _batch_qs(batch_id)
    data = [{
        "id": str(s.id),
        "status": s.segmentation_status,
        "detected": s.particle_count,
        "error": s.segmentation_error,
    } for s in subs]
    done = all(d["status"] in (SegmentationStatus.DONE, SegmentationStatus.FAILED) for d in data)
    return JsonResponse({"items": data, "all_done": done})


@login_required
@role_required(is_admin)
@require_POST
def bulk_batch_save(request, batch_id):
    subs = list(_batch_qs(batch_id))
    if not subs:
        return HttpResponseBadRequest("Batch not found.")
    commodity = subs[0].commodity
    valid = {c["value"] for c in commodity.annotation_classes()}

    saved = skipped = 0
    for s in subs:
        cls = (request.POST.get(f"class_{s.id}") or "").strip()
        wraw = (request.POST.get(f"weight_{s.id}") or "").strip()
        craw = (request.POST.get(f"count_{s.id}") or "").strip()
        if not cls:                       # left blank → skip this image
            skipped += 1
            continue
        if cls not in valid:
            skipped += 1
            continue
        if s.segmentation_status != SegmentationStatus.DONE:
            skipped += 1
            continue
        try:
            weight = Decimal(wraw).quantize(Decimal("0.01")) if wraw else None
        except (InvalidOperation, TypeError):
            weight = None
        try:
            count = int(craw) if craw else s.particle_count
        except (TypeError, ValueError):
            count = s.particle_count

        with transaction.atomic():
            # Single class per plate: every detected grain gets this class.
            s.particles.all().update(label=cls, uncertain=False)
            s.class_weights = {cls: str(weight)} if weight is not None else {}
            s.total_weight_g = weight
            s.measurements_done = True
            s.status = SubmissionStatus.QC_APPROVED
            s.qc_reviewer = request.user
            s.capture_quality_scores = {
                **(s.capture_quality_scores or {}),
                "provided_class": cls,
                "provided_counts": {cls: count},
                "provided_count": count,
                "provided_weight_g": str(weight) if weight is not None else None,
            }
            s.save()
        saved += 1

    AuditLog.record(user=request.user, action=AuditAction.EXPORT,
                    entity_type="bulk_import_save", entity_id=batch_id,
                    payload={"saved": saved, "skipped": skipped})
    messages.success(request, f"Saved {saved} plate(s) as export-ready."
                     + (f" {skipped} skipped." if skipped else ""))
    return redirect("dashboard:bulk_batch", batch_id=batch_id)
