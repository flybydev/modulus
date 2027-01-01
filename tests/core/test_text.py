# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tests for shortening a text (modulus/core/text.py)."""

import json

import pytest

from modulus.core.text import clip, clip_middle, cut_to, numbered, one_line, start_of


def test_a_text_is_cut_only_past_the_limit_and_says_so():
    cases = [
        (clip("12345678", 8), "12345678"),
        (clip("123456789", 8), "12345..."),
        (clip("two\nlines", 8), "two\nl..."),
        (one_line("  a\n\n b\t c "), "a b c"),
        (one_line("a\n\nb    c", 5), "a b c"),
        (one_line("some  words here", 10), "some wo..."),
        (start_of("12345678", 8), "12345678"),
        (start_of("123456789", 8), "12345678..."),
        (clip_middle("12345678", 8), "12345678"),
        (clip_middle("abcdefghijkl", 8), "ab\n[... 4 characters cut ...]\nghijkl"),
    ]
    assert [got for got, _ in cases] == [wanted for _, wanted in cases]


def test_only_a_number_that_was_shown_chooses_from_a_list():
    typed = {"1": "a", "2": "b", "02": "b", "0": None, "3": None, "-1": None, "": None, "a": None, "²": None, "①": None}
    assert {one: numbered(one, ["a", "b"]) for one in typed} == typed


@pytest.mark.parametrize("letter", ["a", "\u00e9", "\u4e16", '"'])
def test_a_long_text_is_cut_to_its_room_as_json_and_says_so(letter):
    text = cut_to(letter * 100_000, 24 * 1024)
    assert len(json.dumps(text)) < 24 * 1024 + 200
    assert text.startswith(letter * 1000) and text.endswith("of 100000 characters]")
    assert cut_to("short", 24 * 1024) == "short"
