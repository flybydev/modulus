import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from textstats import average_word_length, most_common, word_count


class TextStatsTest(unittest.TestCase):
    def test_word_count(self):
        self.assertEqual(word_count("The cat sat on the mat."), 6)

    def test_average_word_length(self):
        self.assertAlmostEqual(average_word_length("one three"), 4.0)

    def test_average_of_nothing(self):
        self.assertEqual(average_word_length("..."), 0.0)

    def test_most_common(self):
        self.assertEqual(most_common("a b a c a b", 2), [("a", 3), ("b", 2)])


if __name__ == "__main__":
    unittest.main()
