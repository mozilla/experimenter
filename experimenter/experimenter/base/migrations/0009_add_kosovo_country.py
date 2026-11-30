from django.db import migrations


def add_kosovo(apps, schema_editor):
    Country = apps.get_model("base", "Country")

    Country.objects.update_or_create(
        code="XK",
        defaults={"name": "Kosovo"},
        create_defaults={"id": 250, "name": "Kosovo"},
    )


class Migration(migrations.Migration):
    dependencies = [
        ("base", "0008_alter_siteflag_name"),
    ]

    operations = [
        migrations.RunPython(add_kosovo, migrations.RunPython.noop),
    ]
