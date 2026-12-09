"""PDF rendering helpers for payment documents, using the project's Pillow dependency."""

from io import BytesIO
from textwrap import wrap

from django.conf import settings
from django.http import HttpResponse
from django.utils import timezone


def _clean(value):
    """Keep document text compatible with Pillow's default font."""
    return str(value or '').encode('latin-1', 'replace').decode('latin-1')


def payment_document_pdf(title, number, date, customer, rows, description='', status=''):
    """Return a viewable/downloadable A4 PDF with a page footer and optional logo."""
    from PIL import Image, ImageDraw, ImageFont

    scale = 2
    page_width, page_height = 595 * scale, 842 * scale
    margin = 48 * scale
    normal = ImageFont.load_default(size=10 * scale)
    small = ImageFont.load_default(size=8 * scale)
    heading = ImageFont.load_default(size=18 * scale)
    subheading = ImageFont.load_default(size=13 * scale)
    pages = []
    page = Image.new('RGB', (page_width, page_height), 'white')
    draw = ImageDraw.Draw(page)
    y = 42 * scale

    logo_path = getattr(settings, 'PAYMENT_DOCUMENT_LOGO', '')
    if logo_path:
        try:
            with Image.open(logo_path) as logo:
                logo = logo.convert('RGBA')
                logo.thumbnail((110 * scale, 40 * scale))
                page.paste(logo, (margin, y), logo)
        except (OSError, ValueError):
            pass

    company = _clean(getattr(settings, 'PAYMENT_DOCUMENT_COMPANY_NAME', 'HandyConnect'))
    draw.text((margin, y + 44 * scale), company, fill='#163a63', font=heading)
    y += 90 * scale
    draw.text((margin, y), _clean(title), fill='#111827', font=heading)
    draw.text((page_width - margin, y + 5 * scale), _clean(number), fill='#111827', font=subheading, anchor='ra')
    y += 34 * scale
    draw.text((margin, y), f'Date: {_clean(date or timezone.localdate())}', fill='#111827', font=normal)
    if status:
        draw.text((page_width - margin, y), f'Status: {_clean(status)}', fill='#111827', font=normal, anchor='ra')
    y += 38 * scale

    draw.text((margin, y), 'Customer / Recipient', fill='#111827', font=subheading)
    y += 24 * scale
    for line in customer:
        draw.text((margin, y), _clean(line)[:110], fill='#111827', font=normal)
        y += 19 * scale
    y += 12 * scale

    def new_page():
        nonlocal page, draw, y
        pages.append(page)
        page = Image.new('RGB', (page_width, page_height), 'white')
        draw = ImageDraw.Draw(page)
        y = 55 * scale

    def footer(image):
        footer_draw = ImageDraw.Draw(image)
        footer_y = page_height - 55 * scale
        footer_draw.line((margin, footer_y - 18 * scale, page_width - margin, footer_y - 18 * scale), fill='#cbd5e1')
        footer_text = _clean(getattr(settings, 'PAYMENT_DOCUMENT_FOOTER', 'HandyConnect'))[:100]
        brn = _clean(getattr(settings, 'COMPANY_BRN', 'Not configured'))
        vat = _clean(getattr(settings, 'COMPANY_VAT_NUMBER', 'Not configured'))
        footer_draw.text((margin, footer_y), footer_text, fill='#475569', font=small)
        footer_draw.text((page_width - margin, footer_y), f'BRN: {brn}   VAT: {vat}',
                         fill='#475569', font=small, anchor='ra')

    if description:
        draw.text((margin, y), 'Description / Work', fill='#111827', font=subheading)
        y += 24 * scale
        for source_line in _clean(description).splitlines() or ['']:
            for line in wrap(source_line, width=100, break_long_words=True, replace_whitespace=False) or ['']:
                if y > page_height - 130 * scale:
                    footer(page)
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
        footer(page)
        new_page()
    table_header()
    for label, amount in rows:
        label_lines = wrap(_clean(label), width=78, break_long_words=True, replace_whitespace=False) or ['']
        row_height = max(25 * scale, len(label_lines) * 19 * scale)
        if y + row_height > page_height - 90 * scale:
            footer(page)
            new_page()
            table_header()
        for index, line in enumerate(label_lines):
            draw.text((table_left + 8 * scale, y + index * 19 * scale), line, fill='#111827', font=normal)
        if amount is not None:
            draw.text((table_right - 8 * scale, y), f'{amount:,.2f}', fill='#111827', font=normal, anchor='ra')
        y += row_height

    draw.line((table_left, y, table_right, y), fill='#cbd5e1', width=scale)
    total = next((amount for label, amount in reversed(rows) if label.lower().startswith('total')), None)
    if total is not None:
        draw.text((table_right - 8 * scale, y + 12 * scale), f'Total: MUR {total:,.2f}',
                  fill='#111827', font=subheading, anchor='ra')
    pages.append(page)
    for image in pages:
        footer(image)

    buffer = BytesIO()
    pages[0].save(buffer, format='PDF', save_all=True, append_images=pages[1:], resolution=144,
                  title=_clean(f'{title} {number}'))
    response = HttpResponse(buffer.getvalue(), content_type='application/pdf')
    filename = _clean(number).replace(' ', '-')
    response['Content-Disposition'] = f'inline; filename="{filename}.pdf"'
    response['X-Content-Type-Options'] = 'nosniff'
    return response
