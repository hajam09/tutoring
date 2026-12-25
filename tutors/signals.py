from django.db.models.signals import post_save, pre_delete, pre_save
from django.dispatch import receiver

from .models import TutorBadge, TutorQualification
from .private_files import (
    delete_private_file,
    delete_replaced_private_file,
    remember_replaced_private_file,
)


@receiver(pre_save, sender=TutorQualification)
def remember_replaced_certificate(sender, instance, using, **kwargs):
    if not instance.pk:
        return
    remember_replaced_private_file(sender, instance, using)


@receiver(post_save, sender=TutorQualification)
def delete_replaced_certificate(sender, instance, using, **kwargs):
    delete_replaced_private_file(instance, using)


@receiver(pre_delete, sender=TutorQualification)
def delete_qualification_certificate(sender, instance, using, **kwargs):
    delete_private_file(instance, using)


@receiver(pre_save, sender=TutorBadge)
def remember_replaced_badge_evidence(sender, instance, using, **kwargs):
    if not instance.pk:
        return
    remember_replaced_private_file(sender, instance, using)


@receiver(post_save, sender=TutorBadge)
def delete_replaced_badge_evidence(sender, instance, using, **kwargs):
    delete_replaced_private_file(instance, using)


@receiver(pre_delete, sender=TutorBadge)
def delete_badge_evidence(sender, instance, using, **kwargs):
    delete_private_file(instance, using)
