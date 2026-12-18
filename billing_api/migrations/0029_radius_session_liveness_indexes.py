from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("billing_api", "0028_growth_indexes")]

    operations = [
        migrations.AddIndex(
            model_name="radiussession",
            index=models.Index(fields=["tenant", "stopped_at", "last_interim_at"], name="radius_tenant_active_idx"),
        ),
        migrations.AddIndex(
            model_name="radiussession",
            index=models.Index(fields=["tenant", "customer", "started_at"], name="radius_tenant_usage_idx"),
        ),
    ]
