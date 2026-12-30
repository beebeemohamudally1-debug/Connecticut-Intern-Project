"""Turns an uploaded handyman photo into a small square JPEG that is safe to show to customers."""
import uuid
from io import BytesIO

from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from PIL import Image, ImageOps

MAX_MB = 2
SIDE = 512                          # pixels: sharp enough for the largest avatar on a phone
MAX_SIDE = 10000                    # an image larger than this is refused before it is decoded
FORMATS = {'JPEG', 'MPO', 'PNG'}    # MPO is the JPEG that many phone cameras write

WRONG_TYPE = 'Choose a JPG or PNG image.'


def prepare_photo(upload):
    """The photo as a new file: turned upright, cropped to a square, resized and renamed.
    Rebuilding the picture also drops everything hidden in the original, such as where it was taken."""
    if upload.size > MAX_MB * 1024 * 1024:
        raise ValidationError(f'The photo is larger than {MAX_MB} MB.')
    try:
        upload.seek(0)
        with Image.open(upload) as image:
            if image.format not in FORMATS:
                raise ValidationError(WRONG_TYPE)
            if max(image.size) > MAX_SIDE:
                raise ValidationError('The photo is too large. Choose one under 10,000 pixels wide and high.')
            image = ImageOps.exif_transpose(image).convert('RGBA')
            square = ImageOps.fit(image, (SIDE, SIDE), Image.Resampling.LANCZOS)
            result = Image.new('RGB', square.size, 'white')         # JPEG has no transparency
            result.paste(square, mask=square.getchannel('A'))
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError):
        raise ValidationError(WRONG_TYPE)
    out = BytesIO()
    result.save(out, 'JPEG', quality=88)
    return ContentFile(out.getvalue(), name=f'{uuid.uuid4().hex}.jpg')
