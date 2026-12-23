from django.db import migrations, models

# Free keeps six months of readings; the other plans keep them as long as the terms do.
FREE_RETENTION_DAYS = 180


def seed_free_retention(apps, schema_editor):
    apps.get_model("registry", "Plan").objects.filter(code="free").update(retention_days=FREE_RETENTION_DAYS)


class Migration(migrations.Migration):

    dependencies = [
        ("registry", "0025_plan_limit_hits"),
    ]

    operations = [
        migrations.AddField(
            model_name="plan",
            name="retention_days",
            field=models.PositiveIntegerField(blank=True, null=True),
        ),
        migrations.RunPython(seed_free_retention, migrations.RunPython.noop),
    ]
