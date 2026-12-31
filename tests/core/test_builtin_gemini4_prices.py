# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The code pack's default models have built-in prices, so installing it under a budget needs no [prices]."""
import pytest

from modulus.core.resources.llm.prices import price_for


@pytest.mark.parametrize("model, price", [
    ("gemini-4-hydrogen", {"input": 1.50, "output": 7.50}),
    ("gemini-4-neon", {"input": 3.00, "output": 15.00}),
    ("gemini-4-carbon", {"input": 4.00, "output": 20.00}),
])
def test_gemini_4_models_are_priced(model, price):
    found = price_for(model, {})
    assert found is not None
    assert found["input"] == price["input"] and found["output"] == price["output"]
