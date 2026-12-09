"""ACT-53: overlapping secrets are masked together, never leaving part of one visible."""

import random
import string
import time
import tracemalloc
from typing import Any

from act_ci.security import SecretMasker


def test_overlapping_secrets_leave_nothing_visible() -> None:
    masker = SecretMasker(["abcdefgh12345", "12345xyzzy"])
    assert masker.mask("x=abcdefgh12345xyzzy y") == "x=*** y"


def test_secret_inside_another_secret() -> None:
    masker = SecretMasker(["outer-secret-value", "secret"])
    assert masker.mask("a outer-secret-value b secret c") == "a *** b *** c"


def test_adjacent_secrets_stay_separate() -> None:
    masker = SecretMasker(["alpha1", "beta22"])
    assert masker.mask("alpha1beta22") == "******"


def test_repeated_and_self_overlapping_needles() -> None:
    masker = SecretMasker(["abab"])
    assert masker.mask("ababab ab") == "*** ab"
    assert masker.mask("") == ""
    assert masker.mask("nothing here") == "nothing here"


def test_no_character_of_any_secret_survives_random_overlaps() -> None:
    rng = random.Random(53)
    alphabet = "abcxyz123"
    for _ in range(300):
        secrets = ["".join(rng.choice(alphabet) for _ in range(rng.randint(4, 9))) for _ in range(3)]
        text = "".join(rng.choice(alphabet) for _ in range(60))
        for s in secrets:
            pos = rng.randint(0, len(text))
            text = text[:pos] + s + text[pos:]
        masked = SecretMasker(secrets).mask(text)
        for s in secrets:
            assert s not in masked
        # Every character position covered by a secret occurrence is masked.
        covered = [False] * len(text)
        for s in secrets:
            i = text.find(s)
            while i != -1:
                for k in range(i, i + len(s)):
                    covered[k] = True
                i = text.find(s, i + 1)
        kept = "".join(ch for ch, c in zip(text, covered) if not c)
        assert masked.replace("***", "") == kept


# ---- Against a slow reference, on many random cases ----


def _reference_mask(text: str, needles: list[str]) -> str:
    """Mark every character covered by an occurrence of any needle, and every boundary strictly
    inside one, then replace each joined run of covered characters with "***"."""
    covered = [False] * len(text)
    joined = [False] * (len(text) + 1)  # joined[i]: characters i - 1 and i are in one occurrence
    for needle in needles:
        for i in range(len(text) - len(needle) + 1):
            if text.startswith(needle, i):
                for k in range(i, i + len(needle)):
                    covered[k] = True
                for k in range(i + 1, i + len(needle)):
                    joined[k] = True
    out: list[str] = []
    for i, ch in enumerate(text):
        if not covered[i]:
            out.append(ch)
        elif i == 0 or not covered[i - 1] or not joined[i]:
            out.append("***")
    return "".join(out)


def _random_case(rng: random.Random) -> tuple[list[str], str]:
    alphabet = rng.choice(["ab", "abc", "ab*", "aab", "01", "abcd", "a*b\n "])

    def word(low: int, high: int) -> str:
        return "".join(rng.choice(alphabet) for _ in range(rng.randint(low, high)))

    secrets: list[str] = []
    for _ in range(rng.randint(1, 4)):
        kind = rng.random()
        if kind < 0.3:
            unit = word(1, 3)
            secrets.append((unit * 8)[: rng.randint(3, 9)])  # periodic
        elif kind < 0.45 and secrets:
            other = rng.choice(secrets)
            start = rng.randint(0, max(0, len(other) - 3))
            secrets.append(other[start : start + rng.randint(3, 6)] or other)  # inside another
        else:
            secrets.append(word(3, 8))
    pieces: list[str] = []
    for _ in range(rng.randint(0, 14)):
        roll = rng.random()
        if roll < 0.5:
            secret = rng.choice(secrets)
            so_far = "".join(pieces)
            # Often continue a secret the text so far ends with the start of: a chain.
            overlap = max(
                (k for k in range(1, len(secret)) if so_far.endswith(secret[:k])), default=0
            )
            if rng.random() < 0.5:
                overlap = 0
            pieces.append(secret[overlap:] + secret * rng.randint(0, 2))
        else:
            pieces.append(word(0, 6))
    return secrets, "".join(pieces)


def test_matches_a_slow_reference_on_random_overlaps() -> None:
    rng = random.Random(5353)
    for case in range(6000):
        secrets, text = _random_case(rng)
        masker = SecretMasker(secrets)
        expected = _reference_mask(text, masker._needles)
        assert masker.mask(text) == expected, (case, secrets, text)


def test_matches_the_reference_on_long_repeating_runs() -> None:
    rng = random.Random(77)
    for case in range(400):
        unit = "".join(rng.choice("ab") for _ in range(rng.randint(1, 4)))
        secrets = [(unit * 20)[: rng.randint(3, 12)] for _ in range(rng.randint(1, 3))]
        if rng.random() < 0.5:
            secrets.append("".join(rng.choice("ab") for _ in range(rng.randint(3, 6))))
        # Long runs, broken now and then, so the run-following code finds where they end.
        text = "".join(
            unit * rng.randint(0, 300) + rng.choice(["", "a", "b", "ab", "x", "ba"])
            for _ in range(rng.randint(1, 5))
        )
        masker = SecretMasker(secrets)
        assert masker.mask(text) == _reference_mask(text, masker._needles), (case, secrets)


def test_self_overlapping_matches_collapse() -> None:
    assert SecretMasker(["aaa"]).mask("aaaa") == "***"
    assert SecretMasker(["aaa"]).mask("aaa aaa") == "*** ***"
    assert SecretMasker(["abcab"]).mask("abcabcab") == "***"
    assert SecretMasker(["a*b"]).mask("xa*b*") == "x****"


# ---- Lone surrogates ----


def test_lone_surrogate_secrets_work_and_keep_distinct_fingerprints() -> None:
    # Encoding with "replace" made "\ud800" a "?": the two maskers had one fingerprint.
    assert SecretMasker(["ab\ud800"]).fingerprint() != SecretMasker(["ab?"]).fingerprint()
    # Longer ones failed to build at all (URL and base64 variants), so no log could load.
    masker = SecretMasker(["abc\ud800def"])
    assert masker.mask("x abc\ud800def y") == "x *** y"
    assert masker.fingerprint() != SecretMasker(["abc?def"]).fingerprint()


# ---- Speed and memory on 2 MiB steps ----

_STEP = 2 * 1024 * 1024


def _replace_one_by_one(needles: list[str], text: str) -> str:
    """The masking before ACT-53, as a speed baseline."""
    for needle in needles:
        if needle in text:
            text = text.replace(needle, "***")
    return text


def _best_time(func: Any, *args: Any) -> float:
    best = float("inf")
    for _ in range(3):
        started = time.perf_counter()
        func(*args)
        best = min(best, time.perf_counter() - started)
    return best


def _many_secrets(count: int, every_line: bool) -> tuple[list[str], str]:
    rng = random.Random(count)
    chars = string.ascii_letters + string.digits
    secrets = ["".join(rng.choice(chars) for _ in range(24)) for _ in range(count)]
    lines = []
    size = 0
    i = 0
    while size < _STEP:
        value = secrets[i % count] if every_line or i % 50 == 0 else "nothing"
        line = f"INFO building module xyz step ok value={value}\n"
        lines.append(line)
        size += len(line)
        i += 1
    return secrets, "".join(lines)[:_STEP]


def _speed_cases() -> list[tuple[str, list[str], str]]:
    return [
        ("dense 3-character secret", ["abc"], "abc" * (_STEP // 3)),
        ("two repeating secrets", ["0000", "00000000"], "0" * _STEP),
        ("four repeating secrets", ["aaa", "aaaa", "aaaaa", "aaaaaa"], "a" * _STEP),
        ("100 secrets on every line", *_many_secrets(100, every_line=True)),
        ("100 secrets now and then", *_many_secrets(100, every_line=False)),
        ("500 secrets now and then", *_many_secrets(500, every_line=False)),
    ]


def test_masking_a_two_mib_step_is_about_as_fast_as_replacing() -> None:
    """Masking the union of ranges took 0.3 to 2.3 s for these dense cases (str.replace: 5 ms)."""
    for name, secrets, text in _speed_cases():
        masker = SecretMasker(secrets)
        baseline = _best_time(_replace_one_by_one, masker._needles, text)
        took = _best_time(masker.mask, text)
        assert took <= 2.5 * baseline + 0.05, f"{name}: {took:.3f} s, replace {baseline:.3f} s"


def test_masking_memory_grows_with_masked_groups_not_matches() -> None:
    """Keeping every match as a tuple used 190 MB to 1.15 GB for these cases."""
    for name, secrets, text in _speed_cases()[:3] + [
        ("chained secrets", ["abc", "cab"], "abc" * (_STEP // 3)),
    ]:
        masker = SecretMasker(secrets)
        tracemalloc.start()
        try:
            masker.mask(text)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        # The result and a copy or two of the 2 MiB text, nothing per match.
        assert peak < 16 * 1024 * 1024, f"{name}: {peak / 1e6:.0f} MB"
