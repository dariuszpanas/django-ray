"""Add nullable Ray target pool intent and per-attempt provenance fields (#700)."""

from __future__ import annotations

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("django_ray", "0029_lease_engine_and_hot_indexes"),
    ]

    operations = [
        migrations.AddField(
            model_name="raytaskexecution",
            name="ray_target_pool",
            field=models.CharField(
                blank=True,
                help_text=(
                    "Immutable JSON list of named Ray targets selected when this task was enqueued"
                ),
                max_length=2500,
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="raytaskexecution",
            name="ray_target_key",
            field=models.CharField(
                blank=True,
                help_text="Named Ray target key selected for the current attempt",
                max_length=64,
                null=True,
            ),
        ),
        migrations.AddIndex(
            model_name="raytaskexecution",
            index=models.Index(
                condition=models.Q(("ray_target_key__isnull", False)),
                fields=["ray_target_key"],
                name="ray_task_target_key_idx",
            ),
        ),
        migrations.AddField(
            model_name="taskattempt",
            name="execution_generation",
            field=models.PositiveBigIntegerField(
                blank=True,
                editable=False,
                help_text="Observed execution generation archived for this attempt",
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="taskattempt",
            name="ray_target_key",
            field=models.CharField(
                blank=True,
                editable=False,
                help_text="Observed named Ray target key archived for this attempt",
                null=True,
                max_length=64,
            ),
        ),
        migrations.AddField(
            model_name="taskattempt",
            name="ray_job_id",
            field=models.CharField(
                blank=True,
                editable=False,
                help_text="Observed Ray Job ID archived for this attempt",
                max_length=255,
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="taskattempt",
            name="ray_address",
            field=models.CharField(
                blank=True,
                editable=False,
                help_text="Observed Ray cluster address archived for this attempt",
                max_length=255,
                null=True,
            ),
        ),
    ]
