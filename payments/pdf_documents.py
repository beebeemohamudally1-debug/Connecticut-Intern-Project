"""PDF rendering helpers for payment documents, using the project's Pillow dependency."""

from io import BytesIO

from django.conf import settings
from django.http import HttpResponse
from django.utils import timezone


def _clean(value):
    """Normalize user supplied text while retaining supported Unicode characters."""
    return str(value or '').replace('\x00', '')


def _font(ImageFont, size, bold=False):
    """Use a scalable system font when one is available on the host."""
    configured = getattr(settings, 'PAYMENT_DOCUMENT_FONT', '')
    candidates = [configured] if configured else []
    candidates += [
        'C:/Windows/Fonts/arialbd.ttf' if bold else 'C:/Windows/Fonts/arial.ttf',
        '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf' if bold else '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
        '/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf' if bold else '/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf',
    ]
    for candidate in candidates:
        if candidate:
            try:
                return ImageFont.truetype(candidate, size=size)
            except OSError:
                continue
    return ImageFont.load_default(size=size)


def fit_text(draw, text, font, width):
    """text, cut short with "…" so it fits in width. '' when not even "…" fits (it always ends)."""
    if draw.textlength(text, font=font) <= width:
        return text
    while text:
        text = text[:-1].rstrip()
        if draw.textlength(text + '…', font=font) <= width:
            return text + '…'
    return ''


def payment_document_pdf(title, number, date, customer, rows, description='', status=''):
    """Return a viewable/downloadable A4 PDF with a page footer and optional logo."""
    from PIL import Image, ImageDraw, ImageFont

    scale = 2
    page_width, page_height = 595 * scale, 842 * scale
    margin = 48 * scale
    normal = _font(ImageFont, 10 * scale)
    small = _font(ImageFont, 8 * scale)
    heading = _font(ImageFont, 18 * scale, bold=True)
    subheading = _font(ImageFont, 13 * scale, bold=True)
    pages = []
    page = Image.new('RGB', (page_width, page_height), 'white')
    draw = ImageDraw.Draw(page)
    y = 42 * scale

    from site_settings.values import current
    site = current()                                  # logo, company details, BRN, VAT (admin Settings page)

    logo_path = site.logo_path
    if logo_path:
        try:
            with Image.open(logo_path) as logo:
                logo = logo.convert('RGBA')
                logo.thumbnail((110 * scale, 40 * scale))
                page.paste(logo, (margin, y), logo)
        except (OSError, ValueError):
            pass

    # A long company name gets a smaller font (down to 11 pt), then is cut short, so it stays on the page
    company = _clean(site.company_name)
    name_font, size = heading, 18
    while size > 11 and draw.textlength(company, font=name_font) > page_width - 2 * margin:
        size -= 1
        name_font = _font(ImageFont, size * scale, bold=True)
    company = fit_text(draw, company, name_font, page_width - 2 * margin)
    draw.text((margin, y + 44 * scale), company, fill='#163a63', font=name_font)
    y += 90 * scale
    draw.text((margin, y), _clean(title), fill='#111827', font=heading)
    draw.text((page_width - margin, y + 5 * scale), _clean(number), fill='#111827', font=subheading, anchor='ra')
    y += 34 * scale
    draw.text((margin, y), f'Date: {_clean(date or timezone.localdate())}', fill='#111827', font=normal)
    if status:
        draw.text((page_width - margin, y), f'Status: {_clean(status)}', fill='#111827', font=normal, anchor='ra')
    y += 38 * scale

    def new_page():
        nonlocal page, draw, y
        pages.append(page)
        page = Image.new('RGB', (page_width, page_height), 'white')
        draw = ImageDraw.Draw(page)
        y = 55 * scale

    def footer(image, page_number):
        footer_draw = ImageDraw.Draw(image)
        footer_y = page_height - 55 * scale
        footer_draw.line((margin, footer_y - 18 * scale, page_width - margin, footer_y - 18 * scale), fill='#cbd5e1')
        width = page_width - 2 * margin
        brn_vat = fit_text(footer_draw, f'BRN: {_clean(site.brn)}   VAT: {_clean(site.vat_number)}', small, width)
        room = width - footer_draw.textlength(brn_vat, font=small) - 24 * scale
        for line_number, footer_text in enumerate(site.footer_lines):
            footer_text = fit_text(footer_draw, _clean(footer_text), small, room)   # fits beside BRN and VAT
            footer_draw.text((margin, footer_y + line_number * 16 * scale), footer_text, fill='#475569', font=small)
        footer_draw.text((page_width - margin, footer_y), brn_vat,
                         fill='#475569', font=small, anchor='ra')
        footer_draw.text((page_width - margin, footer_y + 16 * scale), f'Page {page_number}',
                         fill='#64748b', font=small, anchor='ra')

    def lines_for(text, font, max_width):
        """Wrap against measured font widths so long text stays inside the page."""
        result = []
        for source in _clean(text).splitlines() or ['']:
            line = ''
            for word in source.split():
                candidate = f'{line} {word}'.strip()
                if line and draw.textlength(candidate, font=font) > max_width:
                    result.append(line)
                    line = word
                else:
                    line = candidate
                while line and draw.textlength(line, font=font) > max_width:
                    split_at = len(line) - 1
                    while split_at > 1 and draw.textlength(line[:split_at], font=font) > max_width:
                        split_at -= 1
                    result.append(line[:split_at])
                    line = line[split_at:]
            result.append(line)
        return result

    draw.text((margin, y), 'Customer / Recipient', fill='#111827', font=subheading)
    y += 24 * scale
    for line in customer:
        for wrapped_line in lines_for(line, normal, page_width - 2 * margin):
            if y > page_height - 150 * scale:
                new_page()
            draw.text((margin, y), wrapped_line, fill='#111827', font=normal)
            y += 19 * scale
    y += 12 * scale

    if description:
        draw.text((margin, y), 'Description / Work', fill='#111827', font=subheading)
        y += 24 * scale
        for line in lines_for(description, normal, page_width - 2 * margin):
            if y > page_height - 130 * scale:
                new_page()
            draw.text((margin, y), line, fill='#111827', font=normal)
            y += 19 * scale
        y += 12 * scale

    table_left, table_right = margin, page_width - margin

    def table_header():
        nonlocal y
        draw.rounded_rectangle((table_left, y, table_right, y + 28 * scale), radius=3 * scale, fill='#163a63')
        draw.text((table_left + 8 * scale, y + 5 * scale), 'Item', fill='white', font=subheading)
        draw.text((table_right - 8 * scale, y + 5 * scale), 'Amount (MUR)', fill='white', font=subheading, anchor='ra')
        y += 38 * scale

    if y > page_height - 180 * scale:
        new_page()
    table_header()
    for label, amount in rows:
        label_lines = []
        for paragraph in _clean(label).splitlines() or ['']:
            label_lines.extend(lines_for(paragraph, normal, (table_right - table_left) * 0.68))
        row_height = max(25 * scale, len(label_lines) * 19 * scale)
        if y + row_height > page_height - 150 * scale:
            new_page()
            table_header()
        for index, line in enumerate(label_lines):
            draw.text((table_left + 8 * scale, y + index * 19 * scale), line, fill='#111827', font=normal)
        if amount is not None:
            draw.text((table_right - 8 * scale, y), f'{amount:,.2f}', fill='#111827', font=normal, anchor='ra')
        y += row_height

    draw.line((table_left, y, table_right, y), fill='#cbd5e1', width=scale)
    pages.append(page)
    for page_number, image in enumerate(pages, start=1):
        footer(image, page_number)

    buffer = BytesIO()
    pages[0].save(buffer, format='PDF', save_all=True, append_images=pages[1:], resolution=144,
                  title=_clean(f'{title} {number}'))
    response = HttpResponse(buffer.getvalue(), content_type='application/pdf')
    filename = _clean(number).replace(' ', '-')
    response['Content-Disposition'] = f'inline; filename="{filename}.pdf"'
    response['X-Content-Type-Options'] = 'nosniff'
    return response
