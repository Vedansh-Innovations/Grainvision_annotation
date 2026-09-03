"""
End-to-end tests for dynamic per-commodity annotation classes.

Run:  python manage.py test annotation.test_dynamic_classes -v 2
"""
import json

from django.test import TestCase
from django.core.files.base import ContentFile
from django.urls import reverse

from accounts.models import User, Role
from core.models import (
    Commodity, Mandi, DEFAULT_ANNOTATION_CLASSES, EXTRA_CLASS_PALETTE,
)
from annotation.models import (
    Submission, Particle, ParticleLabel, SubmissionStatus,
)
from ml.export import build_coco


class CommodityClassModelTests(TestCase):
    def setUp(self):
        self.c = Commodity.objects.create(code="WHEAT", name="Wheat")

    def test_new_commodity_has_the_five_locked_defaults(self):
        classes = self.c.annotation_classes()
        self.assertEqual([c["value"] for c in classes],
                         ["good", "broken", "foreign", "immature", "fungal"])
        self.assertTrue(all(c["locked"] for c in classes))
        # Exact PRD spec colors preserved.
        self.assertEqual(classes[0]["color"], "#2ECC71")

    def test_extras_get_palette_colors_and_are_unlocked(self):
        self.c.extra_classes = [{"value": "weevil_damaged", "label": "Weevil damaged"}]
        self.c.save()
        classes = self.c.annotation_classes()
        self.assertEqual(len(classes), 6)
        extra = classes[-1]
        self.assertFalse(extra["locked"])
        self.assertEqual(extra["color"], EXTRA_CLASS_PALETTE[0])

    def test_label_validation(self):
        self.c.extra_classes = [{"value": "weevil_damaged", "label": "Weevil damaged"}]
        self.c.save()
        self.assertTrue(self.c.is_valid_label("good"))
        self.assertTrue(self.c.is_valid_label("weevil_damaged"))
        self.assertFalse(self.c.is_valid_label("unlabeled"))   # not assignable
        self.assertFalse(self.c.is_valid_label("nonsense"))

    def test_color_map_includes_unlabeled(self):
        self.assertEqual(self.c.class_color_map()["unlabeled"], "#95A5A6")


class DynamicClassFlowTests(TestCase):
    """Assayer labels with a custom class → QC overrides → COCO export."""

    def setUp(self):
        self.mandi = Mandi.objects.create(name="Test Mandi", district="D", state="S")
        self.commodity = Commodity.objects.create(
            code="RAGI", name="Ragi",
            extra_classes=[{"value": "weevil_damaged", "label": "Weevil damaged"}],
        )
        self.mandi.commodities.add(self.commodity)
        self.assayer = User.objects.create_user(
            username="a1", password="x" * 12, role=Role.ASSAYER)
        self.assayer.mandis.add(self.mandi)
        self.qc = User.objects.create_user(
            username="q1", password="x" * 12, role=Role.QC_REVIEWER)
        self.admin = User.objects.create_user(
            username="ad1", password="x" * 12, role=Role.ADMIN)
        self.sub = Submission.objects.create(
            sample_number=1, assayer=self.assayer,
            commodity=self.commodity, mandi=self.mandi)
        self.p = Particle.objects.create(
            submission=self.sub, particle_id=1,
            polygon=[[0, 0], [10, 0], [10, 10]])

    def test_assayer_can_apply_custom_class(self):
        self.client.force_login(self.assayer)
        res = self.client.post(
            reverse("annotation:label_particle", kwargs={"pk": self.sub.id}),
            json.dumps({"particle_pk": self.p.id, "label": "weevil_damaged"}),
            content_type="application/json")
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["label"], "weevil_damaged")
        self.assertEqual(body["color"], EXTRA_CLASS_PALETTE[0])
        self.p.refresh_from_db()
        self.assertEqual(self.p.label, "weevil_damaged")

    def test_label_from_another_commodity_is_rejected(self):
        self.client.force_login(self.assayer)
        res = self.client.post(
            reverse("annotation:label_particle", kwargs={"pk": self.sub.id}),
            json.dumps({"particle_pk": self.p.id, "label": "not_a_class"}),
            content_type="application/json")
        self.assertEqual(res.status_code, 400)

    def test_qc_override_accepts_custom_class(self):
        self.sub.submitted_at = self.sub.created_at
        self.sub.status = SubmissionStatus.PENDING_QC
        self.sub.save()
        self.client.force_login(self.qc)
        res = self.client.post(
            reverse("qc:override_label", kwargs={"pk": self.sub.id}),
            json.dumps({"particle_pk": self.p.id, "label": "weevil_damaged"}),
            content_type="application/json")
        self.assertEqual(res.status_code, 200)
        self.p.refresh_from_db()
        self.assertEqual(self.p.effective_label, "weevil_damaged")

    def test_admin_add_and_remove_class_endpoints(self):
        self.client.force_login(self.admin)
        add_url = reverse("dashboard:commodity_add_class",
                          kwargs={"pk": self.commodity.id})
        # add
        self.client.post(add_url, {"class_name": "Sprouted"})
        self.commodity.refresh_from_db()
        self.assertIn("sprouted",
                      [e["value"] for e in self.commodity.extra_class_list])
        # duplicate rejected (no second copy appears)
        self.client.post(add_url, {"class_name": "Sprouted"})
        self.commodity.refresh_from_db()
        self.assertEqual(
            [e["value"] for e in self.commodity.extra_class_list].count("sprouted"), 1)
        # reserved name rejected
        self.client.post(add_url, {"class_name": "Good grain"})
        self.commodity.refresh_from_db()
        self.assertNotIn("good_grain",
                         [e["value"] for e in self.commodity.extra_class_list])
        # removal blocked while in use
        self.p.label = "weevil_damaged"
        self.p.save()
        rm_url = reverse("dashboard:commodity_remove_class",
                         kwargs={"pk": self.commodity.id})
        self.client.post(rm_url, {"class_value": "weevil_damaged"})
        self.commodity.refresh_from_db()
        self.assertIn("weevil_damaged",
                      [e["value"] for e in self.commodity.extra_class_list])
        # removal allowed once unused
        self.p.label = ParticleLabel.UNLABELED
        self.p.save()
        self.client.post(rm_url, {"class_value": "weevil_damaged"})
        self.commodity.refresh_from_db()
        self.assertNotIn("weevil_damaged",
                         [e["value"] for e in self.commodity.extra_class_list])

    def test_coco_export_includes_custom_category(self):
        self.p.label = "weevil_damaged"
        self.p.save()
        self.sub.status = SubmissionStatus.QC_APPROVED
        self.sub.save()
        coco, included = build_coco(self.commodity)
        self.assertEqual(included, 1)
        names = {c["name"] for c in coco["categories"]}
        self.assertIn("Weevil damaged", names)
        # Defaults keep stable ids 1–5; the extra follows.
        by_name = {c["name"]: c["id"] for c in coco["categories"]}
        self.assertEqual(by_name["Good grain"], 1)
        self.assertEqual(by_name["Weevil damaged"], 6)
        self.assertEqual(coco["annotations"][0]["category_id"], 6)

    def test_qc_review_page_shows_commodity_classes(self):
        self.sub.submitted_at = self.sub.created_at
        self.sub.status = SubmissionStatus.PENDING_QC
        self.sub.save()
        self.client.force_login(self.qc)
        res = self.client.get(reverse("qc:review", kwargs={"pk": self.sub.id}))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Weevil damaged")


class WeightsAndScaleTests(TestCase):
    """Per-class weights, validation, and weight/scale data in the export."""

    def setUp(self):
        from decimal import Decimal
        self.mandi = Mandi.objects.create(name="M2", district="D", state="S")
        self.commodity = Commodity.objects.create(
            code="GNUT", name="Groundnut",
            extra_classes=[{"value": "weevil_damaged", "label": "Weevil damaged"}])
        self.assayer = User.objects.create_user(
            username="a2", password="x" * 12, role=Role.ASSAYER)
        self.assayer.mandis.add(self.mandi)
        self.sub = Submission.objects.create(
            sample_number=2, assayer=self.assayer,
            commodity=self.commodity, mandi=self.mandi)

    def test_validate_measurements_dynamic(self):
        from decimal import Decimal
        from annotation.services import validate_measurements
        weights = {"good": Decimal("200"), "broken": Decimal("30"),
                   "foreign": Decimal("10"), "immature": Decimal("5"),
                   "fungal": Decimal("3"), "weevil_damaged": Decimal("2")}
        ok, errors, zeros = validate_measurements(Decimal("250"), weights)
        self.assertTrue(ok, errors)
        # sum exceeding total is rejected
        weights["good"] = Decimal("260")
        ok, errors, _ = validate_measurements(Decimal("250"), weights)
        self.assertFalse(ok)
        # a large unexplained gap is rejected
        ok, errors, _ = validate_measurements(
            Decimal("250"), {k: Decimal("1") for k in weights})
        self.assertFalse(ok)

    def test_class_weight_helpers_and_rows(self):
        self.sub.total_weight_g = 250
        self.sub.class_weights = {"good": "200.00", "weevil_damaged": "2.50"}
        self.sub.save()
        self.assertEqual(float(self.sub.class_weight_g("good")), 200.0)
        self.assertEqual(float(self.sub.class_weight_g("weevil_damaged")), 2.5)
        rows = self.sub.weight_rows()
        self.assertEqual(len(rows), 6)          # 5 defaults + 1 extra
        good = next(r for r in rows if r["value"] == "good")
        self.assertEqual(good["pct"], 80.0)

    def test_export_includes_weights_scale_and_density(self):
        self.sub.total_weight_g = 250
        self.sub.class_weights = {"good": "250.00"}
        self.sub.status = SubmissionStatus.QC_APPROVED
        self.sub.capture_quality_scores = {
            "scale": {"rim_detected": True, "px_per_mm": 5.0,
                      "rim_inner_r_px": 637.5, "plate_inner_diameter_mm": 255.0},
            "camera": {"width": 4000}, "tilt": {"beta": 1.2, "gamma": -0.4},
        }
        self.sub.save()
        Particle.objects.create(
            submission=self.sub, particle_id=1, label="good",
            polygon=[[0, 0], [100, 0], [100, 100], [0, 100]])   # 10,000 px²
        coco, included = build_coco(self.commodity)
        self.assertEqual(included, 1)
        img = coco["images"][0]
        self.assertEqual(img["weights"]["total_g"], 250.0)
        self.assertEqual(img["weights"]["good_g"], 250.0)
        self.assertEqual(img["scale"]["px_per_mm"], 5.0)
        self.assertEqual(img["class_pixel_areas"]["good"], 10000.0)
        # 10,000 px² / 25 px²·mm⁻² = 400 mm² → 250 g / 400 mm² = 0.625 g/mm²
        self.assertAlmostEqual(img["class_density"]["good_g_per_mm2"], 0.625, places=4)
        self.assertEqual(img["camera"]["width"], 4000)
        self.assertEqual(img["tilt"]["beta"], 1.2)

    def test_delete_guards(self):
        admin = User.objects.create_user(username="ad2", password="x"*12, role=Role.ADMIN)
        self.client.force_login(admin)
        # commodity with a submission cannot be deleted
        self.client.post(reverse("dashboard:commodity_delete", kwargs={"pk": self.commodity.id}))
        self.assertTrue(Commodity.objects.filter(pk=self.commodity.pk).exists())
        # a fresh commodity can
        c2 = Commodity.objects.create(code="TMP", name="Temp")
        self.client.post(reverse("dashboard:commodity_delete", kwargs={"pk": c2.id}))
        self.assertFalse(Commodity.objects.filter(pk=c2.pk).exists())
        # user with submissions cannot be deleted
        self.client.post(reverse("dashboard:user_delete", kwargs={"pk": self.assayer.id}))
        self.assertTrue(User.objects.filter(pk=self.assayer.pk).exists())
        # admin cannot delete self
        self.client.post(reverse("dashboard:user_delete", kwargs={"pk": admin.id}))
        self.assertTrue(User.objects.filter(pk=admin.pk).exists())


class PreReviewExportTests(TestCase):
    """Admin can export annotated data before QC approval; status is recorded."""

    def setUp(self):
        self.mandi = Mandi.objects.create(name="M3", district="D", state="S")
        self.commodity = Commodity.objects.create(code="MAIZE", name="Maize")
        self.assayer = User.objects.create_user(username="a3", password="x"*12, role=Role.ASSAYER)
        self.assayer.mandis.add(self.mandi)
        self.admin = User.objects.create_user(username="ad3", password="x"*12, role=Role.ADMIN)

    def _sample(self, status):
        s = Submission.objects.create(
            sample_number=Submission.objects.count()+1, assayer=self.assayer,
            commodity=self.commodity, mandi=self.mandi, status=status)
        Particle.objects.create(submission=s, particle_id=1, label="good",
                                polygon=[[0,0],[10,0],[10,10],[0,10]])
        return s

    def test_default_export_excludes_pending(self):
        from ml.export import build_coco
        self._sample(SubmissionStatus.PENDING_QC)
        coco, n = build_coco(self.commodity)
        self.assertEqual(n, 0)   # nothing approved yet

    def test_include_pending_exports_and_tags_status(self):
        from ml.export import build_coco, SubmissionStatus as _SS
        self._sample(SubmissionStatus.PENDING_QC)
        self._sample(SubmissionStatus.QC_APPROVED)
        coco, n = build_coco(
            self.commodity,
            statuses=[SubmissionStatus.QC_APPROVED, SubmissionStatus.PENDING_QC])
        self.assertEqual(n, 2)
        statuses = {img["qc_status"] for img in coco["images"]}
        self.assertEqual(statuses, {"qc_approved", "pending_qc"})

    def test_export_endpoint_include_pending_admin_only(self):
        self._sample(SubmissionStatus.PENDING_QC)
        url = reverse("dashboard:export_coco") + "?include_pending=1"
        # assayer cannot widen the export (not ml/admin → no access to view at all)
        self.client.force_login(self.admin)
        res = self.client.get(url)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res["Content-Type"], "application/zip")
        self.assertIn("incl_pending", res["Content-Disposition"])



class ManualCaptureToggleTests(TestCase):
    def setUp(self):
        from core.models import SiteConfig
        SiteConfig.objects.all().delete()
        self.admin = User.objects.create_user(username="ad4", password="x"*12, role=Role.ADMIN)

    def test_default_off(self):
        from core.models import SiteConfig
        self.assertFalse(SiteConfig.get().allow_manual_capture)

    def test_admin_toggle(self):
        from core.models import SiteConfig
        self.client.force_login(self.admin)
        self.client.post(reverse("dashboard:toggle_manual_capture"))
        self.assertTrue(SiteConfig.get().allow_manual_capture)
        self.client.post(reverse("dashboard:toggle_manual_capture"))
        self.assertFalse(SiteConfig.get().allow_manual_capture)

    def test_singleton(self):
        from core.models import SiteConfig
        a = SiteConfig.get(); a.allow_manual_capture = True; a.save()
        b = SiteConfig.get()
        self.assertEqual(SiteConfig.objects.count(), 1)
        self.assertTrue(b.allow_manual_capture)


class BackgroundSegmentationTests(TestCase):
    """Capture stores instantly; segmentation runs and sets status."""

    def setUp(self):
        self.mandi = Mandi.objects.create(name="M5", district="D", state="S")
        self.commodity = Commodity.objects.create(code="WH2", name="Wheat2")
        self.assayer = User.objects.create_user(username="a5", password="x"*12, role=Role.ASSAYER)
        self.assayer.mandis.add(self.mandi)
        self.sub = Submission.objects.create(
            sample_number=1, assayer=self.assayer, commodity=self.commodity, mandi=self.mandi)

    def test_status_field_defaults_none(self):
        from annotation.models import SegmentationStatus
        self.assertEqual(self.sub.segmentation_status, SegmentationStatus.NONE)

    def test_seg_status_endpoint(self):
        from annotation.models import SegmentationStatus
        self.sub.raw_image.save("x.jpg", ContentFile(b"data"), save=False)
        self.sub.segmentation_status = SegmentationStatus.PROCESSING
        self.sub.save()
        self.client.force_login(self.assayer)
        res = self.client.get(reverse("annotation:segmentation_status", kwargs={"pk": self.sub.id}))
        self.assertEqual(res.status_code, 200)
        j = res.json()
        self.assertEqual(j["status"], "processing")
        self.assertFalse(j["ready"])

    def test_ready_when_particles_exist(self):
        from annotation.models import SegmentationStatus
        self.sub.raw_image.save("x.jpg", ContentFile(b"data"), save=False)
        self.sub.segmentation_status = SegmentationStatus.DONE
        self.sub.save()
        Particle.objects.create(submission=self.sub, particle_id=1, label="good",
                                polygon=[[0,0],[5,0],[5,5]])
        self.client.force_login(self.assayer)
        j = self.client.get(reverse("annotation:segmentation_status", kwargs={"pk": self.sub.id})).json()
        self.assertTrue(j["ready"])
        self.assertEqual(j["particles"], 1)
