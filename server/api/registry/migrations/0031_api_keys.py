import uuid

import django.db.models.deletion
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models


def copy_keys(apps, schema_editor):
    Owner = apps.get_model("registry", "Owner")
    ApiKey = apps.get_model("registry", "ApiKey")
    ApiKey.objects.bulk_create(
        ApiKey(owner_id=owner_id, name="Existing key", key_hash=key_hash, created_at=created_at)
        for owner_id, key_hash, created_at in Owner.objects.exclude(api_key_hash=None).values_list(
            "id", "api_key_hash", "created_at"
        )
    )


class Migration(migrations.Migration):

    dependencies = [
        ("registry", "0030_copy_alarm_rules"),
    ]

    operations = [
        migrations.CreateModel(
            name="ApiKey",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("name", models.CharField(max_length=100)),
                ("key_hash", models.CharField(max_length=64, unique=True)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("expires_at", models.DateTimeField(blank=True, null=True)),
                (
                    "owner",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="api_keys",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={"db_table": "api_keys"},
        ),
        # Owners keep their hash, so undoing this only drops the table.
        migrations.RunPython(copy_keys, migrations.RunPython.noop),
    ]
