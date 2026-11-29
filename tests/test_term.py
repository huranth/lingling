"""The shared yes/no prompt."""

import unittest
from unittest.mock import patch

from lingling import term


class ConfirmTest(unittest.TestCase):
    """Confirm accepts the default on Enter and only y words as yes."""

    def ask(self, answer, default=True):
        """Run the prompt with a canned answer."""
        with patch("builtins.input", return_value=answer):
            return term.confirm("Proceed? ", default=default)

    def test_enter_accepts_the_default(self):
        """An empty answer takes the default, here yes."""
        self.assertTrue(self.ask(""))

    def test_enter_can_mean_no(self):
        """An empty answer takes a no default."""
        self.assertFalse(self.ask("", default=False))

    def test_answers(self):
        """Only y words accept; everything else declines."""
        cases = [
            ("y", True),
            ("Y", True),
            ("yes", True),
            ("n", False),
            ("no", False),
            ("maybe", False),
        ]

        for answer, expected in cases:
            with self.subTest(answer=answer):
                self.assertEqual(self.ask(answer), expected)

    def test_eof_declines(self):
        """A closed stdin never counts as yes."""
        with patch("builtins.input", side_effect=EOFError):
            self.assertFalse(term.confirm("Proceed? "))
