from functools import partial

from django.db import transaction
from django.db.models.signals import post_save, pre_delete, pre_save
from django.dispatch import receiver

from .models import TutorQualification


@receiver(pre_save, sender=TutorQualification)
def remember_replaced_certificate(sender, instance, using, **kwargs):
    if not instance.pk:
        return
    old_name = (
        sender._default_manager.using(using)
        .filter(pk=instance.pk)
        .values_list("certificate", flat=True)
        .first()
    )
    new_name = instance.certificate.name if instance.certificate else ""
    if old_name and old_name != new_name:
        instance._replaced_certificate_name = old_name


@receiver(post_save, sender=TutorQualification)
def delete_replaced_certificate(sender, instance, using, **kwargs):
    old_name = getattr(instance, "_replaced_certificate_name", None)
    if not old_name:
        return
    del instance._replaced_certificate_name
    storage = instance._meta.get_field("certificate").storage
    transaction.on_commit(
        partial(storage.delete, old_name),
        using=using,
    )


@receiver(pre_delete, sender=TutorQualification)
def delete_qualification_certificate(sender, instance, using, **kwargs):
    if not instance.certificate:
        return
    storage = instance._meta.get_field("certificate").storage
    name = instance.certificate.name
    transaction.on_commit(
        partial(storage.delete, name),
        using=using,
    )
