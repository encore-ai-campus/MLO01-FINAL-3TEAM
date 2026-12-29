"""Estimate a printed page's baseline and map OCR coordinates back to the upload."""
from dataclasses import dataclass
from math import ceil, floor
from statistics import median

from PIL import Image


@dataclass(frozen=True)
class Geometry:
    size: tuple
    inverse: object = None

    def locator(self, bounds):
        if self.inverse is None:
            return bounds
        import numpy as np

        left, top, right, bottom = bounds
        corners = [(x, y, 1) for x in (left, right) for y in (top, bottom)]
        points = np.clip(np.array(corners) @ self.inverse.T, (0, 0), self.size)
        lower = points.min(axis=0)
        upper = points.max(axis=0)
        return floor(lower[0]), floor(lower[1]), ceil(upper[0]), ceil(upper[1])


def _angle(mask):
    # Score horizontal ink concentration across several rows. A single border
    # or logo is not evidence of text direction.
    import numpy as np

    h, w = mask.shape
    ys, xs = np.nonzero(mask)
    if len(xs) < 120 or len(xs) > w * h * .40 or np.ptp(ys) < h * .2:
        return 0
    step = max(1, len(xs) // 45000)
    xs, ys = xs[::step].astype(float), ys[::step].astype(float)

    def score(a):
        rows = np.rint(ys - xs * np.tan(np.deg2rad(a))).astype(int)
        bands = np.bincount(rows - rows.min()).astype(float)
        np.minimum(bands, .6 * w / step, out=bands)
        return bands @ bands

    base = score(0)
    candidate = max(range(-10, 11), key=score)
    if not candidate or score(candidate) < 1.12 * base:
        return 0
    return float(max(np.arange(candidate - .7, candidate + .71, .1), key=score))


def _scale(mask):
    """Estimate character height on merged glyphs instead of Hangul strokes."""
    import cv2
    import numpy as np

    count, _ = cv2.connectedComponents(mask)
    if not 16 <= count <= 25000:
        return 1
    joined = cv2.dilate(mask, np.ones((3, 3), np.uint8))
    _, _, stats, _ = cv2.connectedComponentsWithStats(joined)
    heights = [int(y) - 2 for x, y in stats[1:, 2:4] if 5 <= y <= 70 and 4 <= x <= 120]
    if len(heights) >= 12:
        size = median(heights)
        if 7 <= size <= 18:
            return min(3, max(2, round(30 / size)))
    return 1


def prepare_scan(image):
    identity = Geometry(image.size)
    w, h = image.size
    if min(w, h) < 96:
        return image, identity
    import cv2
    import numpy as np

    cv2.setNumThreads(1)
    ratio = min(1, 1200 / max(w, h))
    thumb = image.convert("L")
    if ratio < 1:
        thumb = thumb.resize((round(w * ratio), round(h * ratio)), Image.Resampling.BILINEAR)
    mask = cv2.adaptiveThreshold(np.asarray(thumb), 255, cv2.ADAPTIVE_THRESH_MEAN_C,
                                 cv2.THRESH_BINARY_INV, 25, 18)
    angle = _angle(mask)
    scale = _scale(mask) if ratio == 1 else 1
    if not angle and scale == 1:
        return image, identity
    matrix = cv2.getRotationMatrix2D((w / 2, h / 2), angle, scale)
    width = ceil(abs(matrix[0, 0]) * w + abs(matrix[0, 1]) * h)
    height = ceil(abs(matrix[1, 0]) * w + abs(matrix[1, 1]) * h)
    if max(width, height) > 12000 or width * height > 12_000_000:
        return image, identity
    matrix[:, 2] += ((width - w) / 2, (height - h) / 2)
    result = cv2.warpAffine(np.asarray(image), matrix, (width, height),
                            flags=cv2.INTER_CUBIC, borderValue=(255, 255, 255))
    return Image.fromarray(result), Geometry((w, h), cv2.invertAffineTransform(matrix))
