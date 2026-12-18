"""Целевые проверки JPEG и штатного детектора, запускаемые через Compose."""

import unittest
from unittest.mock import patch

import cv2
import numpy as np

from video.frames import FaceDetector, jpeg_dimensions


def encode(image: np.ndarray) -> bytes:
    success, data = cv2.imencode(".jpg", image)
    if not success:
        raise AssertionError("Could not encode generated test image")
    return data.tobytes()


class VideoFramesTest(unittest.TestCase):
    def test_jpeg_dimensions(self):
        image = np.zeros((480, 640, 3), dtype=np.uint8)
        self.assertEqual(jpeg_dimensions(encode(image), 640, 480), (640, 480))

    def test_oversized_frame_rejected_from_header(self):
        image = np.zeros((481, 641, 3), dtype=np.uint8)
        with patch("video.frames.cv2.imdecode", side_effect=AssertionError):
            with self.assertRaisesRegex(ValueError, "dimensions exceed"):
                jpeg_dimensions(encode(image), 640, 480)

    def test_non_jpeg_or_truncated_frame_rejected(self):
        data = encode(np.zeros((40, 50, 3), dtype=np.uint8))
        for invalid in (b"", b"fake jpeg data", data[:-2], b"\xff\xd8" + data[2:10] + b"\xff\xd9"):
            with self.subTest(length=len(invalid)), self.assertRaises(ValueError):
                jpeg_dimensions(invalid, 640, 480)

    def test_empty_frame_yields_real_jpeg_without_faces(self):
        detector = FaceDetector()
        image = np.full((120, 160, 3), fill_value=128, dtype=np.uint8)
        count, result = detector.process(encode(image), 160, 120)
        output = cv2.imdecode(np.frombuffer(result, dtype=np.uint8), cv2.IMREAD_COLOR)
        self.assertEqual(count, 0)
        np.testing.assert_array_equal(output, image)


if __name__ == "__main__":
    unittest.main()
