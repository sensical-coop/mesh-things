from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("registry", "0032_plan_prices"),
    ]

    operations = [
        migrations.AddField(model_name="mesh", name="broker_password", field=models.TextField(blank=True, null=True)),
    ]
