"""Informational straight-line comparisons; never change attendance or money."""
from dataclasses import dataclass
from math import asin, cos, isfinite, radians, sin, sqrt


@dataclass(frozen=True)
class DistancePolicy:
    tolerance_m: float = 200
    max_accuracy_m: float = 100


@dataclass(frozen=True)
class DistanceAssessment:
    status: str
    distance_m: float | None = None


def _number(value):
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if isfinite(value) else None


def coordinates(latitude, longitude):
    latitude, longitude = _number(latitude), _number(longitude)
    if latitude is None or longitude is None:
        return None
    if -90 <= latitude <= 90 and -180 <= longitude <= 180:
        return latitude, longitude
    return None


def distance_metres(first, second):
    """Haversine distance, including across the antimeridian."""
    a, b = radians(first[0]), radians(second[0])
    dlat = b - a
    dlon = radians(second[1] - first[1])
    h = sin(dlat / 2)**2 + cos(a) * cos(b) * sin(dlon / 2)**2
    return 2 * 6371000 * asin(sqrt(max(0, min(1, h))))


def distance_policy():
    from django.conf import settings

    tolerance = _number(getattr(settings, 'VISIT_DISTANCE_TOLERANCE_METRES', 200))
    accuracy = _number(getattr(settings, 'VISIT_MAX_GPS_ACCURACY_METRES', 100))
    if tolerance is None or accuracy is None or tolerance <= 0 or accuracy <= 0:
        return None
    return DistancePolicy(tolerance, accuracy)


def assess_location(reference, latitude, longitude, accuracy, policy):
    observed = coordinates(latitude, longitude)
    if observed is None:
        return DistanceAssessment('not_recorded')
    if reference is None:
        return DistanceAssessment('unverified')
    if policy is None:
        return DistanceAssessment('unconfigured')
    distance = distance_metres(reference, observed)
    accuracy = _number(accuracy)
    if accuracy is None or accuracy < 0 or accuracy > policy.max_accuracy_m:
        return DistanceAssessment('unreliable', distance)
    # Only flag when even the near side of the reported uncertainty is outside.
    if distance - accuracy > policy.tolerance_m:
        status = 'outside'
    elif distance + accuracy <= policy.tolerance_m:
        status = 'inside'
    else:
        status = 'borderline'
    return DistanceAssessment(status, distance)


def confirmed_location(job):
    location = getattr(job, 'address_location', None)
    if (location and job.address.strip() and location.address_snapshot == job.address
            and coordinates(location.latitude, location.longitude) is not None):
        return location
    return None


def reference_coordinates(job):
    location = confirmed_location(job)
    return coordinates(location.latitude, location.longitude) if location else None


def confirmation_token(job):
    location = getattr(job, 'address_location', None)
    return location.confirmed_at.isoformat() if location else ''


def time_log_assessments(log, reference, policy):
    return (
        assess_location(reference, log.clock_in_latitude, log.clock_in_longitude,
                        log.clock_in_accuracy, policy),
        assess_location(reference, log.clock_out_latitude, log.clock_out_longitude,
                        log.clock_out_accuracy, policy) if log.clocked_out_at else None,
    )


def absence_assessment(attempt, reference, policy):
    if attempt.status == 'absent' and attempt.reported_at:
        return assess_location(reference, attempt.latitude, attempt.longitude,
                               attempt.accuracy, policy)
    return None


def distance_warning_count(job, logs, attempts, policy):
    reference = reference_coordinates(job)
    if reference is None or policy is None:
        return 0
    checks = [check for log in logs for check in time_log_assessments(log, reference, policy)]
    checks.extend(absence_assessment(a, reference, policy) for a in attempts)
    return sum(check is not None and check.status == 'outside' for check in checks)
