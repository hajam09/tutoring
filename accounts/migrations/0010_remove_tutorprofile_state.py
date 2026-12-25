from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0009_parentlink_adult_consent_at_and_more"),
        ("tutors", "0001_transfer_tutorprofile"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[],
            state_operations=[
                migrations.DeleteModel(name="TutorProfile"),
            ],
        ),
    ]
