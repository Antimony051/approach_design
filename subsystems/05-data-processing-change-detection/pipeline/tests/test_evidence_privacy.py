from unittest.mock import patch
import unittest

import numpy as np

from findings.privacy import EvidencePrivacy, contains_person


class EvidencePrivacyTests(unittest.TestCase):
    def test_margin_and_detected_people_are_withheld(self):
        image = np.full((240, 320, 3), 104, np.uint8)
        operator = np.zeros(image.shape[:2], bool)
        operator[:, :20] = True
        guard = EvidencePrivacy(operator)
        with patch("findings.privacy.contains_person", return_value=False) as detector:
            self.assertIsNone(guard.crop(image, (65, 0, 136, 160)))
            detector.assert_not_called()
            cropped = guard.crop(image, (76, 10, 156, 167))
            self.assertEqual(cropped.shape, (157, 80, 3))
        with patch("findings.privacy.contains_person", return_value=True):
            self.assertIsNone(guard.crop(image, (128, 20, 214, 180)))
        self.assertFalse(contains_person(image))
