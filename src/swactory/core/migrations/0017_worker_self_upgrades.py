from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0016_worker_upgrade"),
    ]

    operations = [
        migrations.AddField(
            model_name="worker",
            name="self_upgrades",
            field=models.BooleanField(default=False, editable=False),
        ),
    ]
