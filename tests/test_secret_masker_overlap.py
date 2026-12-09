"""ACT-53: overlapping secrets are masked together, never leaving part of one visible."""

import random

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
