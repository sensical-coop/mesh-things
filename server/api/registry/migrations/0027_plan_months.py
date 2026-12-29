import django.core.validators
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("registry", "0026_plan_retention"),
    ]

    operations = [
        migrations.AddField(
            model_name="accountplan",
            name="ends_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="accountplan",
            name="end_notice_sent_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        # Requests made before plans had a length are taken as a year.
        migrations.AddField(
            model_name="planrequest",
            name="months",
            field=models.PositiveSmallIntegerField(
                default=12,
                validators=[
                    django.core.validators.MinValueValidator(1),
                    django.core.validators.MaxValueValidator(36),
                ],
            ),
            preserve_default=False,
        ),
        migrations.AddField(
            model_name="planrequest",
            name="started_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.RemoveConstraint(
            model_name="planrequest",
            name="uq_plan_request_pending_per_owner",
        ),
        migrations.AddConstraint(
            model_name="planrequest",
            constraint=models.UniqueConstraint(
                condition=models.Q(
                    ("status", "pending"),
                    models.Q(("started_at__isnull", True), ("status", "approved")),
                    _connector="OR",
                ),
                fields=("owner",),
                name="uq_plan_request_open_per_owner",
            ),
        ),
    ]
