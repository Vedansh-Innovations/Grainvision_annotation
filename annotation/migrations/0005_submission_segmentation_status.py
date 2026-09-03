from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("annotation", "0004_submission_class_weights"),
    ]

    operations = [
        migrations.AddField(
            model_name="submission",
            name="segmentation_status",
            field=models.CharField(
                choices=[("none", "Not started"), ("processing", "Processing"),
                         ("done", "Done"), ("failed", "Failed")],
                default="none", max_length=12),
        ),
        migrations.AddField(
            model_name="submission",
            name="segmentation_error",
            field=models.CharField(blank=True, default="", max_length=300),
        ),
    ]
