"""Benchmark candidate only. Do not load OpenCV in the web process or PDF worker."""
from PIL import Image


def correct_scan(image):
    import cv2
    import numpy as np

    cv2.setNumThreads(1)
    gray = cv2.cvtColor(np.asarray(image), cv2.COLOR_RGB2GRAY)
    # Compensate for uneven lighting using a local background estimate.
    background = cv2.dilate(gray, cv2.getStructuringElement(cv2.MORPH_RECT, (29, 29)))
    normalized = cv2.divide(gray, np.maximum(background, 1), scale=255)
    ink = cv2.threshold(normalized, 0, 255, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)[1]
    # Only rotate when several horizontal text runs agree.
    mask = cv2.dilate(ink, np.ones((3, 33), np.uint8))
    angles = []
    for contour in cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)[0]:
        _, (w, h), angle = cv2.minAreaRect(contour)
        if max(w, h) > 150 and max(w, h) > 4 * min(w, h):
            angle -= 90 if w < h else 0
            if abs(angle) < 10:
                angles.append(angle)
    if len(angles) >= 2:
        skew = float(np.median(angles))
        if abs(skew) > .5 and sum(abs(a-skew) < 1 for a in angles) >= 2:
            w, h = image.size
            matrix = cv2.getRotationMatrix2D((w/2, h/2), skew, 1)
            normalized = cv2.warpAffine(normalized, matrix, (w, h), borderValue=255)
    return Image.fromarray(normalized)
