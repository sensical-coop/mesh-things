from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("registry", "0027_plan_months")]

    operations = [
        migrations.AddField(
            model_name="planrequest",
            name="ended_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
