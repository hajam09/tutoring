from django.db import migrations


SCHOOL_SUBJECTS = (
    "Art and Design",
    "Biology",
    "Business Studies",
    "Chemistry",
    "Computing",
    "Design and Technology",
    "Drama",
    "Economics",
    "English",
    "French",
    "Geography",
    "German",
    "History",
    "Mathematics",
    "Music",
    "Physical Education",
    "Physics",
    "Psychology",
    "Religious Studies",
    "Spanish",
)


def add_common_school_subjects(apps, schema_editor):
    Subject = apps.get_model("tutors", "Subject")
    database = schema_editor.connection.alias
    for name in SCHOOL_SUBJECTS:
        if not Subject.objects.using(database).filter(name__iexact=name).exists():
            Subject.objects.using(database).create(name=name, active=True)


class Migration(migrations.Migration):
    dependencies = [
        ("tutors", "0005_subject_tutorqualification"),
    ]

    operations = [
        migrations.RunPython(
            add_common_school_subjects,
            migrations.RunPython.noop,
        ),
    ]
