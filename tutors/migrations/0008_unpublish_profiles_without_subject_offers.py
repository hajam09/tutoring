from django.db import migrations


def unpublish_profiles_without_offers(apps, schema_editor):
    TutorProfile = apps.get_model("tutors", "TutorProfile")
    SubjectOffered = apps.get_model("tutors", "SubjectOffered")
    database = schema_editor.connection.alias
    tutors_with_offers = SubjectOffered.objects.using(database).values("tutor_id")
    (
        TutorProfile.objects.using(database)
        .filter(is_published=True)
        .exclude(pk__in=tutors_with_offers)
        .update(is_published=False)
    )


class Migration(migrations.Migration):
    dependencies = [
        ("tutors", "0007_subjectoffered"),
    ]

    operations = [
        migrations.RunPython(
            unpublish_profiles_without_offers,
            migrations.RunPython.noop,
        ),
    ]
