from unittest import TestCase

from jobs.distance_checks import (
    DistancePolicy, assess_location, coordinates, distance_metres,
)


class DistanceCalculationTests(TestCase):
    def test_coordinates_and_distances(self):
        self.assertEqual(coordinates(0, 0), (0.0, 0.0))
        self.assertIsNone(coordinates(None, 0))
        self.assertIsNone(coordinates(91, 0))
        self.assertIsNone(coordinates(0, -181))
        self.assertIsNone(coordinates('NaN', 0))
        self.assertIsNone(coordinates(0, 'inf'))
        self.assertAlmostEqual(distance_metres((0, 0), (0, .001)), 111.195, places=2)
        self.assertAlmostEqual(distance_metres((0, 179.999), (0, -179.999)), 222.39, places=2)
        self.assertEqual(distance_metres((-20, 57), (-20, 57)), 0)

    def test_reliable_inside_and_outside(self):
        policy = DistancePolicy()
        self.assertEqual(assess_location((0, 0), 0, .001, 20, policy).status, 'inside')
        check = assess_location((0, 0), 0, .003, 100, policy)
        self.assertEqual(check.status, 'outside')
        self.assertAlmostEqual(check.distance_m, 333.585, places=2)
        self.assertEqual(assess_location((0, 0), 0, .002, 30, policy).status, 'borderline')
        self.assertEqual(assess_location((0, 0), 0, .002, 0, policy).status, 'outside')

    def test_missing_reference_bad_accuracy_and_disabled_policy(self):
        policy = DistancePolicy()
        for accuracy in (None, -1, 101, float('nan'), float('inf')):
            with self.subTest(accuracy=accuracy):
                self.assertEqual(assess_location((0, 0), 0, .01, accuracy, policy).status, 'unreliable')
        self.assertEqual(assess_location(None, 0, 0, 10, policy).status, 'unverified')
        self.assertEqual(assess_location((0, 0), None, 0, 10, policy).status, 'not_recorded')
        self.assertEqual(assess_location((0, 0), 0, .01, 10, None).status, 'unconfigured')
        self.assertEqual(assess_location((0, 0), 0, .003, 100, DistancePolicy(500, 100)).status, 'inside')
