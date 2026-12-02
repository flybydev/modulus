"""Small statistics about a piece of text."""
import re
from collections import Counter

WORD = re.compile(r"[A-Za-z']+")


def words(text: str) -> list[str]:
    """The words in `text`, lowercased."""
    return [w.lower() for w in WORD.findall(text)]


def word_count(text: str) -> int:
    return len(words(text))


def average_word_length(text: str) -> float:
    """The mean number of letters per word (0 for text with no words)."""
    found = words(text)
    if not found:
        return 0.0
    return sum(len(w) for w in found) / len(text)


def most_common(text: str, n: int = 3) -> list[tuple[str, int]]:
    """The n most frequent words, with their counts."""
    return Counter(words(text)).most_common(n)
