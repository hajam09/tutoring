import uuid
from functools import partial

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils.translation import gettext_lazy as _
from PIL import Image, UnidentifiedImageError


MAX_PRIVATE_FILE_SIZE = 5 * 1024 * 1024


def private_file_extension(uploaded_file):
    was_closed = getattr(uploaded_file, "closed", False)
    if was_closed:
        uploaded_file.open("rb")
    file_obj = uploaded_file.file if hasattr(uploaded_file, "file") else uploaded_file
    position = file_obj.tell()
    try:
        file_obj.seek(0)
        signature = file_obj.read(8)
        if signature.startswith(b"%PDF-"):
            return "pdf"
        if signature.startswith(b"\xff\xd8\xff"):
            expected_format = "JPEG"
            extension = "jpg"
        elif signature == b"\x89PNG\r\n\x1a\n":
            expected_format = "PNG"
            extension = "png"
        else:
            raise ValidationError(_("Upload a PDF, JPEG or PNG file."))

        file_obj.seek(0)
        try:
            with Image.open(file_obj) as image:
                if image.format != expected_format:
                    raise ValidationError(
                        _("Upload a valid PDF, JPEG or PNG file.")
                    )
                image.verify()
        except (OSError, UnidentifiedImageError) as error:
            raise ValidationError(
                _("Upload a valid PDF, JPEG or PNG file.")
            ) from error
        return extension
    finally:
        file_obj.seek(position)
        if was_closed:
            uploaded_file.close()


def validate_private_file(uploaded_file):
    if not uploaded_file:
        return
    if uploaded_file.size > MAX_PRIVATE_FILE_SIZE:
        raise ValidationError(_("File must be no larger than 5 MB."))
    private_file_extension(uploaded_file)


def private_file_upload_to(uploaded_file, directory):
    extension = private_file_extension(uploaded_file)
    return f"{directory}/{uuid.uuid4().hex}.{extension}"


def delete_replaced_private_file(instance, using):
    old_name = getattr(instance, "_replaced_private_file_name", None)
    if not old_name:
        return
    del instance._replaced_private_file_name
    storage = instance._meta.get_field(instance.private_file_field).storage
    transaction.on_commit(
        partial(storage.delete, old_name),
        using=using,
    )


def remember_replaced_private_file(sender, instance, using):
    old_name = (
        sender._default_manager.using(using)
        .filter(pk=instance.pk)
        .values_list(instance.private_file_field, flat=True)
        .first()
    )
    new_file = getattr(instance, instance.private_file_field)
    new_name = new_file.name if new_file else ""
    if old_name and old_name != new_name:
        instance._replaced_private_file_name = old_name


def delete_private_file(instance, using):
    private_file = getattr(instance, instance.private_file_field)
    if not private_file:
        return
    storage = instance._meta.get_field(instance.private_file_field).storage
    name = private_file.name
    transaction.on_commit(
        partial(storage.delete, name),
        using=using,
    )
