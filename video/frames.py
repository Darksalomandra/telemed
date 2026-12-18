"""Проверка JPEG и синхронная обработка кадра в выделенном потоке."""

import threading

import cv2
import numpy as np

MAX_JPEG_BYTES = 256 * 1024
MAX_JPEG_WIDTH = 640
MAX_JPEG_HEIGHT = 480
_SUPPORTED_SOF = {0xC0, 0xC1, 0xC2}
_OTHER_SOF = {0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
_UNEXPECTED_BEFORE_SOF = {0x00, 0x01, *range(0xD0, 0xDB), 0xFF} | _OTHER_SOF


def jpeg_dimensions(data: bytes, max_width: int, max_height: int) -> tuple[int, int]:
    """Прочитать размеры из заголовка до выделения массива средствами OpenCV."""
    if len(data) < 14 or not data.startswith(b"\xff\xd8") or not data.endswith(b"\xff\xd9"):
        raise ValueError("Invalid JPEG")

    position = 2
    for _ in range(64):
        if data[position : position + 1] != b"\xff":
            break
        for _ in range(16):
            if data[position : position + 1] != b"\xff":
                break
            position += 1
        if position + 3 > len(data):
            break
        marker = data[position]
        position += 1
        if marker in _UNEXPECTED_BEFORE_SOF:
            break

        segment_size = int.from_bytes(data[position : position + 2], "big")
        if segment_size < 2 or position + segment_size > len(data) - 2:
            break

        if marker in _SUPPORTED_SOF:
            if segment_size < 11 or data[position + 2] != 8:
                break
            height = int.from_bytes(data[position + 3 : position + 5], "big")
            width = int.from_bytes(data[position + 5 : position + 7], "big")
            components = data[position + 7]
            if components not in (1, 3) or segment_size != 8 + 3 * components:
                break
            if not (1 <= width <= max_width and 1 <= height <= max_height):
                raise ValueError("JPEG dimensions exceed the configured limits")
            return width, height

        position += segment_size
    raise ValueError("JPEG has no supported frame header")


class FaceDetector:
    def __init__(self) -> None:
        cv2.setNumThreads(1)
        self._cascade_path = cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
        self._classifiers = threading.local()
        self._new_classifier()

    def _new_classifier(self) -> cv2.CascadeClassifier:
        classifier = cv2.CascadeClassifier(self._cascade_path)
        if classifier.empty():
            raise RuntimeError("Haar cascade unavailable")
        return classifier

    def process(self, data: bytes, width: int, height: int) -> tuple[int, bytes]:
        classifier = getattr(self._classifiers, "classifier", None)
        if classifier is None:
            classifier = self._new_classifier()
            self._classifiers.classifier = classifier

        try:
            image = cv2.imdecode(
                np.frombuffer(data, dtype=np.uint8),
                cv2.IMREAD_COLOR | cv2.IMREAD_IGNORE_ORIENTATION,
            )
            if image is None or image.shape[:2] != (height, width):
                raise ValueError("Could not decode JPEG")
            gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
            detection_width = min(width, 320)
            detection_height = max(1, round(height * detection_width / width))
            if detection_width < width:
                gray = cv2.resize(gray, (detection_width, detection_height), interpolation=cv2.INTER_AREA)

            faces = classifier.detectMultiScale(
                cv2.equalizeHist(gray), scaleFactor=1.1, minNeighbors=5, minSize=(20, 20)
            )
            for x, y, face_width, face_height in faces:
                left = round(x * width / detection_width)
                top = round(y * height / detection_height)
                right = min(width - 1, round((x + face_width) * width / detection_width))
                bottom = min(height - 1, round((y + face_height) * height / detection_height))
                cv2.rectangle(image, (left, top), (right, bottom), (0, 255, 0), 2)
            encoded, result = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 68])
            if not encoded:
                raise ValueError("Could not encode JPEG")
            return len(faces), result.tobytes()
        except cv2.error as exc:
            raise ValueError("Could not process JPEG") from exc
