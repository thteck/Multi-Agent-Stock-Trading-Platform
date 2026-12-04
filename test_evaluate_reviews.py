from contextlib import redirect_stdout
from datetime import date
from io import StringIO
import unittest
from unittest.mock import patch, mock_open

import evaluate_reviews as evaluation


class ReviewEvaluationTests(unittest.TestCase):
    def test_offline_preview_never_calls_model(self):
        with patch("sys.argv", ["evaluate_reviews"]), patch.object(evaluation, "generate") as call:
            output = StringIO()
            with redirect_stdout(output):
                self.assertEqual(evaluation.main(), 0)
            self.assertEqual(len(output.getvalue().splitlines()), 4)
            call.assert_not_called()

    def test_cutoff_day_excluded(self):
        csv = "time,open,high,low,close\n2025-05-20,3,4,2,3\n2025-05-21,6,7,5,6"
        with patch("builtins.open", mock_open(read_data=csv)):
            _, result = next(evaluation.historical("prices.csv", [date(2025, 5, 21)]))
        self.assertEqual(result["evidence"]["daily"]["bar_date"], "2025-05-20")
