"""Privacy screening for raw-source evidence crops."""

from pathlib import Path
from threading import local

import cv2
import numpy as np


models = local()


def contains_person(image):
    if image.size == 0:
        return True
    scale = min(1., 640 / max(image.shape[:2]))
    if scale < 1:
        image = cv2.resize(image, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    height, width = image.shape[:2]
    if not hasattr(models, "people"):
        models.people = cv2.HOGDescriptor()
        models.people.setSVMDetector(cv2.HOGDescriptor_getDefaultPeopleDetector())
        face_model = Path(cv2.data.haarcascades) / "haarcascade_frontalface_default.xml"
        models.faces = cv2.CascadeClassifier(str(face_model))
        if models.faces.empty():
            raise ValueError("OpenCV's bundled face detector could not be loaded.")
    if width >= 64 and height >= 128:
        detections, _ = models.people.detectMultiScale(image, winStride=(8, 8), padding=(8, 8), scale=1.08)
        if len(detections):
            return True
    gray = cv2.equalizeHist(cv2.cvtColor(image, cv2.COLOR_BGR2GRAY))
    return len(models.faces.detectMultiScale(gray, scaleFactor=1.12, minNeighbors=4, minSize=(18, 18))) > 0


class EvidencePrivacy:
    def __init__(self, operator):
        self.operator = operator
        self.padding = None if operator is None else cv2.dilate(
            operator.astype(np.uint8), cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (101, 101)))

    def crop(self, image, bounds):
        x0, y0, x1, y1 = bounds
        if min(x1-x0, y1-y0) < 8:
            return None
        if self.padding is not None and self.padding[y0:y1, x0:x1].any():
            return None
        crop = image[y0:y1, x0:x1].copy()
        if self.operator is not None:
            crop[self.operator[y0:y1, x0:x1]] = 128
        if contains_person(crop):
            return None
        return crop
