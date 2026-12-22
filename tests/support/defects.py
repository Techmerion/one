"""How a known defect is written: a test of the rule as it should hold, which fails today because of the defect and
passes once it is fixed (then the strict mark fails the run until it is removed).

Only an AssertionError counts as the defect. A precondition is checked with `given`, which raises SetupError instead:
a broken setup or an unexpected error fails the run, so the mark never hides a test that stopped reaching the
defect."""

import pytest


def defect(severity, ref, text, raises=AssertionError):
    return pytest.mark.xfail(strict=True, raises=raises, reason=f"defect ({severity}, {ref}): {text}")


class SetupError(Exception):
    """A precondition of a defect test failed: the test no longer reaches the defect it names."""


def given(condition, what):
    if not condition:
        raise SetupError(what)
