import os
import uuid

from PIL import Image

from .models import ServiceRequestAttachment

MAX_PHOTOS = 5
MAX_MB = 10
FORMATS = {'JPEG': '.jpg', 'PNG': '.png'}


def check_photo(f):
    """Return (error message, file extension). Checks the size and the real image content."""
    name = os.path.basename(f.name)
    if f.size > MAX_MB * 1024 * 1024:
        return f'{name} is larger than {MAX_MB} MB.', ''
    try:
        f.seek(0)
        with Image.open(f) as img:
            img.verify()
            image_format = img.format
    except Exception:
        return f'{name} is not a valid JPG or PNG image.', ''
    f.seek(0)
    if image_format not in FORMATS:
        return f'{name} must be a JPG or PNG image.', ''
    return '', FORMATS[image_format]


def check_photos(files):
    """An error message for the whole list of uploaded files, or '' when they are all fine."""
    if len(files) > MAX_PHOTOS:
        return f'You can attach up to {MAX_PHOTOS} photos.'
    return ' '.join(message for message, _ in (check_photo(f) for f in files) if message)


def save_photos(service_request, files):
    """Store the photos under random names. If one fails, the files already written are deleted."""
    saved = []
    try:
        for f in files:
            original = os.path.basename(f.name)
            f.name = uuid.uuid4().hex + check_photo(f)[1]      # never trust the uploaded name
            saved.append(ServiceRequestAttachment.objects.create(
                service_request=service_request, image=f, original_name=original[:255]))
    except OSError:
        for photo in saved:
            photo.image.delete(save=False)
        raise
    return saved