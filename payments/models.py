import uuid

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
        STRIPE = "STRIPE", _("Stripe")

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
    payer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="payment_entries_as_payer",
        null=True,
        blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    reverses = models.OneToOneField(
        "self",
        on_delete=models.PROTECT,
        related_name="reversal",
        null=True,
        blank=True,
    )
    stripe_checkout = models.ForeignKey(
        "StripeCheckout",
        on_delete=models.PROTECT,
        related_name="payment_entries",
        null=True,
        blank=True,
    )
    stripe_object_id = models.CharField(
        max_length=255,
        unique=True,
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
            if self.reverses.method == self.Method.STRIPE:
                raise ValidationError("Stripe payment entries cannot be reversed.")
        elif self.reverses_id is not None:
            raise ValidationError("Only reversals can reference another entry.")
        if self.method == self.Method.STRIPE:
            if self.stripe_checkout_id is None or self.stripe_object_id is None:
                raise ValidationError("Stripe entries require their Stripe reference.")
            if self.type == self.Type.REVERSAL:
                raise ValidationError("Stripe payment entries cannot be reversed.")
            if self.stripe_checkout.lesson_id != self.lesson_id:
                raise ValidationError("The Stripe checkout must match the lesson.")
        elif self.stripe_checkout_id is not None or self.stripe_object_id is not None:
            raise ValidationError("Only Stripe entries may store Stripe references.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Payment entries cannot be deleted.")

    def __str__(self):
        return f"{self.get_type_display()} for lesson {self.lesson_id}"


class StripeCheckout(models.Model):
    class Status(models.TextChoices):
        OPEN = "OPEN", _("Open")
        PAID = "PAID", _("Paid")
        FAILED = "FAILED", _("Failed")
        REFUND_PENDING = "REFUND_PENDING", _("Refund pending")
        REFUNDED = "REFUNDED", _("Refunded")

    lesson = models.ForeignKey(
        Lesson,
        on_delete=models.PROTECT,
        related_name="stripe_checkouts",
    )
    payer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="stripe_checkouts",
        null=True,
        blank=True,
    )
    amount = models.DecimalField(max_digits=7, decimal_places=2)
    currency = models.CharField(max_length=3, default="GBP")
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.OPEN,
    )
    session_id = models.CharField(max_length=255, unique=True, null=True, blank=True)
    session_url = models.URLField(max_length=2048, blank=True)
    session_expires_at = models.DateTimeField(null=True, blank=True)
    payment_intent_id = models.CharField(max_length=255, blank=True)
    refund_id = models.CharField(max_length=255, blank=True)
    refund_required = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("-created_at", "-pk")
        constraints = [
            models.UniqueConstraint(
                fields=("lesson",),
                condition=Q(status="OPEN"),
                name="one_open_stripe_checkout_per_lesson",
            ),
        ]

    def __str__(self):
        return f"Stripe checkout for lesson {self.lesson_id}"


class StripeWebhookEvent(models.Model):
    event_id = models.CharField(max_length=255, unique=True)
    event_type = models.CharField(max_length=100)
    processed_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.event_type} ({self.event_id})"


class PaymentReceiptQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise ValidationError("Receipts cannot be edited.")

    def delete(self):
        raise ValidationError("Receipts cannot be deleted.")


def generate_receipt_number():
    return f"RCPT-{uuid.uuid4().hex.upper()}"


class PaymentReceipt(models.Model):
    objects = PaymentReceiptQuerySet.as_manager()

    entry = models.OneToOneField(
        PaymentEntry,
        on_delete=models.PROTECT,
        related_name="receipt",
    )
    receipt_number = models.CharField(
        max_length=37,
        unique=True,
        default=generate_receipt_number,
        editable=False,
    )
    issued_at = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError("Receipts cannot be edited.")
        if self.entry.type == PaymentEntry.Type.REVERSAL:
            raise ValidationError("Reversal entries do not have receipts.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Receipts cannot be deleted.")
