from django.db import migrations


BADGE_TYPES = (
    (
        "IDENTITY",
        "Identity",
        "Identity evidence reviewed by the platform.",
        "Upload a current identity document for review.",
    ),
    (
        "ENHANCED_DBS",
        "Enhanced DBS",
        "Enhanced DBS check including the children's barred list.",
        "Upload evidence of an Enhanced DBS check that includes the children's barred list.",
    ),
    (
        "SC_CLEARANCE",
        "SC clearance",
        "Security Check clearance.",
        "Upload clearance evidence or name someone who can confirm your clearance.",
    ),
    (
        "QUALIFICATION",
        "Qualification",
        "A teaching-related qualification has been reviewed.",
        "Upload a certificate or other qualification evidence.",
    ),
    (
        "TRUSTED_BY_SCHOOL",
        "Trusted by a school",
        "A school can confirm its trust in this tutor.",
        "Name a school contact who can confirm your work with them.",
    ),
)


def add_badge_types(apps, schema_editor):
    BadgeType = apps.get_model("tutors", "BadgeType")
    database = schema_editor.connection.alias
    for code, name, description, evidence_guidance in BADGE_TYPES:
        BadgeType.objects.using(database).get_or_create(
            code=code,
            defaults={
                "name": name,
                "description": description,
                "evidence_guidance": evidence_guidance,
                "active": True,
            },
        )


class Migration(migrations.Migration):
    dependencies = [
        ("tutors", "0010_badgetype_tutorbadge"),
    ]

    operations = [
        migrations.RunPython(add_badge_types, migrations.RunPython.noop),
    ]
