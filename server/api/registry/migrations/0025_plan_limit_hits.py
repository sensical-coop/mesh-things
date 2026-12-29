import django.db.models.deletion
import uuid
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("registry", "0024_plans"),
    ]

    operations = [
        migrations.CreateModel(
            name="PlanLimitHit",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                (
                    "kind",
                    models.CharField(
                        choices=[
                            ("meshes", "Meshes"),
                            ("active_devices", "Active devices"),
                            ("sources", "Sources"),
                            ("sinks", "Sinks"),
                        ],
                        max_length=16,
                    ),
                ),
                ("first_at", models.DateTimeField()),
                ("last_at", models.DateTimeField()),
                ("count", models.PositiveIntegerField(default=1)),
                ("offer_sent_at", models.DateTimeField(blank=True, null=True)),
                (
                    "owner",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="plan_limit_hits",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "plan",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="limit_hits", to="registry.plan"
                    ),
                ),
            ],
            options={
                "db_table": "plan_limit_hits",
                "ordering": ["-last_at"],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("owner", "plan", "kind"), name="uq_plan_limit_hit_per_owner_plan_kind"
                    )
                ],
            },
        ),
    ]
