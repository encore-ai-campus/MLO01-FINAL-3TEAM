from unittest import TestCase
from unittest.mock import patch

from PIL import Image, ImageDraw

from apps.skills.policy.scripts import image_numbers
from apps.skills.policy.scripts.ocr_common import Span


def glyphs(*, dot=False, extra_digit=False):
    # A stem of preceding Korean text and the following 원 both project
    # as narrow vertical strips. The digit baseline is four pixels higher.
    line = Image.new("L", (148, 44), 255)
    draw = ImageDraw.Draw(line)
    draw.rectangle((4, 4, 11, 35), fill=0)
    for x in (27, 57, 76, 95):
        draw.rectangle((x, 8, x + 12, 31), fill=0)
    draw.rectangle((45, 29, 49, 31 if dot else 36), fill=0)
    if extra_digit:
        draw.rectangle((114, 8, 126, 31), fill=0)
    else:
        draw.rectangle((110, 4, 131, 35), fill=0)
    return line


class MoneyBoundariesTests(TestCase):
    def test_digits_ignore_taller_korean_neighbors(self):
        crop, = image_numbers.printed_groups(glyphs())
        image, pattern = crop
        self.assertEqual((image.width, pattern), (81, "D,DDD"))

    def test_fourth_digit_after_comma_is_not_a_korean_stem(self):
        self.assertEqual(list(image_numbers.printed_groups(glyphs(extra_digit=True))), [])

    def test_no_comma_guess_for_decimal_point(self):
        amount = Span("2.500원", 0, 0, 148, 44)
        with patch.object(image_numbers, "recognize_batch") as retry:
            review = image_numbers.cross_check(glyphs(dot=True), [amount])
        self.assertEqual(amount.text, "2.500원")
        self.assertIn(id(amount), review)
        retry.assert_not_called()

    def test_missing_leading_group_digit_can_be_restored_but_not_removed(self):
        self.assertTrue(image_numbers.close_digits("10,000", "150,000"))
        self.assertFalse(image_numbers.close_digits("150,000", "10,000"))
        self.assertFalse(image_numbers.close_digits("10,000", "150,100"))

    def test_skip_enlargement_only_for_verified_digits_and_geometry(self):
        for text, expected_calls in (("3,900원", 1), ("33,900원", 2)):
            amount = Span(text, 0, 0, 148, 44)
            with patch.object(image_numbers, "recognize_batch", return_value={0: text[:-1]}) as read:
                review = image_numbers.cross_check(glyphs(), [amount])
            self.assertEqual(read.call_count, expected_calls)
            self.assertEqual(amount.text, text)
            self.assertEqual(id(amount) in review, expected_calls == 2)

    def test_correct_missing_separator_only_with_two_consistent_reads(self):
        for original, first, second, expected in (
                ("33900원", "3,900", "3,900", "3,900원"),
                ("11400원", "1,400", "1,400", "1,400원"),
                ("8 900원", "8,900", "8,900", "8,900원"),
                ("8 900원", "8,900", "8,000", "8 900원"),
                ("13,900원", "3,900", "3,900", "13,900원"),
                ("11400원", "1,500", "1,500", "11400원")):
            with self.subTest(original=original, first=first, second=second):
                amount = Span(original, 0, 0, 148, 44)
                with patch.object(image_numbers, "recognize_batch", side_effect=[{0: first}, {0: second}]):
                    review = image_numbers.cross_check(glyphs(), [amount])
                self.assertEqual(amount.text, expected)
                self.assertIn(id(amount), review)

    def test_tall_span_only_repairs_punctuation_from_unique_word_box(self):
        for dot, second, expected in ((False, "3,900", "3,900원"), (True, "3,900", "3.900원"),
                                      (False, "4,900", "3.900원")):
            image = Image.new("L", (160, 85), 255)
            image.paste(glyphs(dot=dot), (0, 15))
            row = Span("3.900원", 0, 0, 148, 85, words=(("3.900", 27, 23, 81, 29, 50),))
            with patch.object(image_numbers, "recognize_batch", return_value={0: second}):
                self.assertIn(id(row), image_numbers.cross_check(image, [row]))
            self.assertEqual(row.text, expected)

    def test_duplicated_word_boxes_never_supply_an_amount(self):
        word = ("3.900", 27, 8, 81, 29, 50)
        row = Span("3.900원", 0, 0, 148, 85, words=(word, word))
        with patch.object(image_numbers, "recognize_batch") as retry:
            image_numbers.cross_check(glyphs(), [row])
        retry.assert_not_called()
