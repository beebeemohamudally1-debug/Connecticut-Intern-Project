"""The website archives old records by itself every 30 days.

A website only does something when somebody opens a page, so the first signed-in visit after the 30 days starts it.
Once an hour it also looks for archived records that are open again without having sent a signal (restore_reopened)."""
import logging
from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from .services import run_if_due

logger = logging.getLogger(__name__)


class AutomaticArchiveMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response
        self.look_again_at = None

    def __call__(self, request):
        if request.method == 'GET' and getattr(settings, 'ARCHIVE_AUTOMATIC', True):
            now = timezone.now()
            if (self.look_again_at is None or now >= self.look_again_at) and request.user.is_authenticated:
                self.look_again_at = now + timedelta(hours=1)
                try:
                    self.look_again_at = min(self.look_again_at, run_if_due())
                except Exception:       # the page must open even when the archive fails
                    logger.exception('The automatic archive could not run')
        return self.get_response(request)
