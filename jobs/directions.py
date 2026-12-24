"""Google Maps links for the address of a job.

The links are only built here. Nothing is sent to Google until the handyman presses the button, unless the map
preview is switched on by setting GOOGLE_MAPS_EMBED_KEY in .env (see .env.example)."""
import re
from urllib.parse import quote, urlencode

from django.conf import settings

DIRECTIONS = 'https://www.google.com/maps/dir/'
EMBED = 'https://www.google.com/maps/embed/v1/place'


def map_place(address):
    """The address as Google Maps needs it: on one line, and ending with the country. '' when there is none."""
    place = ' '.join((address or '').split()).strip(' ,')
    if place and not re.search(r'\bmauritius\W*$', place, re.IGNORECASE):
        place += ', Mauritius'
    return place


def directions_url(address):
    """Opens the route to this address: the Maps app on a phone, the website on a computer. '' without an address."""
    place = map_place(address)
    return f'{DIRECTIONS}?{urlencode({"api": 1, "destination": place}, quote_via=quote)}' if place else ''


def map_preview_url(address):
    """The map shown inside the job page. '' when there is no address or no key in .env."""
    place, key = map_place(address), settings.GOOGLE_MAPS_EMBED_KEY
    return f'{EMBED}?{urlencode({"key": key, "q": place}, quote_via=quote)}' if place and key else ''
