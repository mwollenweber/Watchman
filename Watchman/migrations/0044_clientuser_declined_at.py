from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('Watchman', '0043_self_serve_signup'),
    ]

    operations = [
        migrations.AddField(
            model_name='clientuser',
            name='declined_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
