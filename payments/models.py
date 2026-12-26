from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.utils.translation import gettext_lazy as _

from bookings.models import Lesson


class PaymentEntryQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise ValidationError("Payment entries cannot be edited.")

    def delete(self):
        raise ValidationError("Payment entries cannot be deleted.")

    def bulk_update(self, objs, fields, batch_size=None):
        raise ValidationError("Payment entries cannot be edited.")


class PaymentEntry(models.Model):
    objects = PaymentEntryQuerySet.as_manager()

    class Status(models.TextChoices):
        UNPAID = "UNPAID", _("Unpaid")
        PAID = "PAID", _("Paid")
        REFUNDED = "REFUNDED", _("Refunded")

    class Type(models.TextChoices):
        PAID = "PAID", _("Paid")
        REFUNDED = "REFUNDED", _("Refunded")
        REVERSAL = "REVERSAL", _("Reversal")

    class Method(models.TextChoices):
        CASH = "CASH", _("Cash")
        BANK_TRANSFER = "BANK_TRANSFER", _("Bank transfer")
        OTHER = "OTHER", _("Other")

    lesson = models.ForeignKey(
        Lesson,
        on_delete=models.PROTECT,
        related_name="payment_entries",
    )
    type = models.CharField(max_length=10, choices=Type.choices)
    amount = models.DecimalField(max_digits=7, decimal_places=2)
    method = models.CharField(max_length=20, choices=Method.choices)
    note = models.CharField(max_length=500, blank=True, default="")
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="recorded_payment_entries",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    reverses = models.OneToOneField(
        "self",
        on_delete=models.PROTECT,
        related_name="reversal",
        null=True,
        blank=True,
    )

    class Meta:
        ordering = ("created_at", "pk")
        constraints = [
            models.CheckConstraint(
                condition=Q(amount__gt=0),
                name="payment_entry_amount_positive",
            ),
        ]

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError("Payment entries cannot be edited.")
        if self.type == self.Type.REVERSAL:
            if self.reverses_id is None:
                raise ValidationError("A reversal must reference an entry.")
            if self.reverses.type == self.Type.REVERSAL:
                raise ValidationError("A reversal cannot reverse another reversal.")
            if self.reverses.type not in {
                self.Type.PAID,
                self.Type.REFUNDED,
            }:
                raise ValidationError("This entry cannot be reversed.")
            if self.reverses.lesson_id != self.lesson_id:
                raise ValidationError("A reversal must reference the same lesson.")
        elif self.reverses_id is not None:
            raise ValidationError("Only reversals can reference another entry.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Payment entries cannot be deleted.")

    def __str__(self):
        return f"{self.get_type_display()} for lesson {self.lesson_id}"
