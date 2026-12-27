"""Optional local lighting correction for unevenly lit paper scans."""
from statistics import median

from PIL import Image

from .document import DocumentError


def uneven_paper(gray):
    """Compare the bright background in tiles. Avoid dark UI or uniformly lit pages."""
    if min(gray.size) < 128:
        return False
    preview = gray.resize((256, 256), Image.Resampling.BILINEAR)
    bright = []
    for x in range(0, 256, 32):
        for y in range(0, 256, 32):
            hist = preview.crop((x, y, x+32, y+32)).histogram()
            pixels = 0
            for value in range(255, -1, -1):
                pixels += hist[value]
                if pixels >= 103:
                    bright.append(value)
                    break
    bright.sort()
    return median(bright) >= 120 and bright[-7] >= 210 and bright[-7] - bright[6] >= 70


def lighting_only(image):
    gray = image.convert("L")
    if not uneven_paper(gray):
        return image
    # Optional worker dependency. No OpenCV import for ordinary scans or the web process.
    try:
        import cv2
        import numpy as np
    except ImportError as error:
        raise DocumentError("이미지 보정에 필요한 OpenCV와 NumPy 설치 상태를 확인해 주세요.") from error

    cv2.setNumThreads(1)
    pixels = np.asarray(gray)
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (29, 29))
    background = cv2.dilate(pixels, kernel)
    np.maximum(background, 1, out=background)
    return Image.fromarray(cv2.divide(pixels, background, scale=255))
