from django.db import migrations, models

# Euros without VAT: a month, a year, and the operator role's monthly add-on. Custom is left
# without a price, since it is agreed with each account.
PRICES = {
    "free": (0, 0, None),
    "medium": (25, 250, 49),
    "large": (149, 1490, 49),
}


def seed_prices(apps, schema_editor):
    Plan = apps.get_model("registry", "Plan")
    for code, (monthly, yearly, operator) in PRICES.items():
        Plan.objects.filter(code=code).update(
            monthly_price=monthly, yearly_price=yearly, operator_monthly_price=operator
        )


def price():
    return models.DecimalField(blank=True, decimal_places=2, max_digits=8, null=True)


class Migration(migrations.Migration):

    dependencies = [
        ("registry", "0031_api_keys"),
    ]

    operations = [
        migrations.AddField(model_name="plan", name="monthly_price", field=price()),
        migrations.AddField(model_name="plan", name="yearly_price", field=price()),
        migrations.AddField(model_name="plan", name="operator_monthly_price", field=price()),
        migrations.RunPython(seed_prices, migrations.RunPython.noop),
    ]
