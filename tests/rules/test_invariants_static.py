"""Static architecture, security, and contract invariant witnesses (zero-DB).

Mirrors tools/check_invariants.py inside pytest so both CI and local test runs enforce the
mechanically verifiable rules extracted from prose documentation.
"""

import pytest

from tools import check_invariants


@pytest.mark.parametrize("check_fn", check_invariants.ALL_CHECKS, ids=lambda fn: fn.__name__)
def test_static_invariant(check_fn):
    errors = check_fn()
    assert not errors, "\n".join(errors)
