"""Framework-independent tests of local work-date boundaries."""
from datetime import date, datetime, timedelta, timezone
from unittest import TestCase
from zoneinfo import ZoneInfo

from .report_warnings import unreported_work_dates


class WorkDatesTests(TestCase):
    tz = ZoneInfo('Indian/Mauritius')
    today = date(2026, 12, 28)

    def at(self, day, hour=0, minute=0):
        return datetime(2026, 12, day, hour, minute, tzinfo=self.tz).astimezone(timezone.utc)

    def dates(self, intervals, reported=(), **kwargs):
        return unreported_work_dates(intervals, reported, now=self.at(28, 12), tz=self.tz, **kwargs)

    def test_no_work(self):
        self.assertEqual(self.dates([]), [])

    def test_multiple_visits_one_report_and_non_work_days_not_due(self):
        self.assertEqual(self.dates([
            (self.at(23, 9), self.at(23, 10)),
            (self.at(23, 13), self.at(23, 15)),
            (self.at(26, 9), self.at(26, 12)),
        ]), [date(2026, 12, 23), date(2026, 12, 26)])
        self.assertEqual(self.dates([
            (self.at(23, 9), self.at(23, 10)),
            (self.at(23, 13), self.at(23, 15)),
            (self.at(26, 9), self.at(26, 12)),
        ], [date(2026, 12, 23)]), [date(2026, 12, 26)])

    def test_midnight_end_is_exclusive_in_mauritius(self):
        self.assertEqual(self.dates([(self.at(25, 23), self.at(26))]), [date(2026, 12, 25)])
        self.assertEqual(self.dates([(self.at(25, 23), self.at(26, 1))]),
                         [date(2026, 12, 25), date(2026, 12, 26)])

    def test_open_interval_counts_elapsed_dates_not_today(self):
        self.assertEqual(self.dates([(self.at(26, 23), self.at(28, 12))]),
                         [date(2026, 12, 26), date(2026, 12, 27)])

    def test_completion_makes_final_work_date_due(self):
        visit = [(self.at(28, 9), self.at(28, 11))]
        self.assertEqual(self.dates(visit), [])
        self.assertEqual(self.dates(visit, include_today=True), [self.today])

    def test_zero_negative_and_future_intervals_ignored(self):
        self.assertEqual(self.dates([
            (self.at(25), self.at(25)),
            (self.at(26, 2), self.at(26)),
            (self.at(28, 13), self.at(29)),
        ], include_today=True), [])

    def test_new_month_and_year_boundary(self):
        now = datetime(2027, 1, 2, 1, tzinfo=self.tz).astimezone(timezone.utc)
        start = datetime(2026, 12, 31, 23, tzinfo=self.tz).astimezone(timezone.utc)
        self.assertEqual(unreported_work_dates([(start, now + timedelta(days=2))], [],
                                               now=now, tz=self.tz),
                         [date(2026, 12, 31), date(2027, 1, 1)])
