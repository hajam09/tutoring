from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.utils.deconstruct import deconstructible


@deconstructible
class PrivateCertificateStorage(FileSystemStorage):
    def __init__(self):
        super().__init__(location=None, base_url=None)

    @property
    def location(self):
        return str(settings.PRIVATE_MEDIA_ROOT)

    @location.setter
    def location(self, value):
        self._location = value

    @property
    def base_url(self):
        return None

    @base_url.setter
    def base_url(self, value):
        self._base_url = value
