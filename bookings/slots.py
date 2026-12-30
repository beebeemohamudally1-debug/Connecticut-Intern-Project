"""When the two visit slots start and end. The one place for these times: what customers read, what the
administrator schedules, and the planned start the handyman's punctuality is measured against."""
from datetime import datetime, time

from django.utils import timezone

MORNING, AFTERNOON = 'morning', 'afternoon'          # ServiceRequest.SLOT_MORNING / SLOT_AFTERNOON
SLOT_HOURS = {MORNING: (time(9), time(12)), AFTERNOON: (time(13), time(17))}


def slot_text(slot, dash='–'):
    """'09:00–12:00', or '' for an unknown slot."""
    hours = SLOT_HOURS.get(slot)
    return f'{hours[0]:%H:%M}{dash}{hours[1]:%H:%M}' if hours else ''


def slot_start(day, slot):
    """The planned start of a visit, as an aware date and time."""
    return timezone.make_aware(datetime.combine(day, SLOT_HOURS.get(slot, SLOT_HOURS[AFTERNOON])[0]))


SLOT_OPTIONS = [(slot, f'{slot.title()} · {slot_text(slot)}') for slot in SLOT_HOURS]     # for a select box


def slot_end(day, slot):
    """When the slot is over, as an aware date and time."""
    return timezone.make_aware(datetime.combine(day, SLOT_HOURS.get(slot, SLOT_HOURS[AFTERNOON])[1]))
