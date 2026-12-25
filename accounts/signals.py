from django.db.models.signals import post_save
from django.dispatch import receiver

from tutors.models import TutorProfile

from .models import ParentProfile, StudentProfile, User


@receiver(post_save, sender=User)
def create_role_profile(sender, instance, created, **kwargs):
    if not created:
        return

    profile_model = {
        User.Role.TUTOR: TutorProfile,
        User.Role.STUDENT: StudentProfile,
        User.Role.PARENT: ParentProfile,
    }.get(instance.role)
    if profile_model is not None:
        profile_model.objects.get_or_create(user=instance)
