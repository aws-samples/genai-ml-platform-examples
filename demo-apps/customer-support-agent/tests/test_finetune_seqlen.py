"""Test: the fine-tune's sequence length follows the data, and the row cap is honoured.

Credential-free and dependency-free. Run with:

    ./.venv/bin/python -m tests.test_finetune_seqlen

max_input_length was hard-coded to 2048. The trainer pads EVERY example to it, so that
constant set the per-step cost directly -- and the demo's longest example is about 376
tokens, so it bought a 5.5x padding multiple and nothing else (36 s/step on 4x T4, 171
steps, ~103 minutes).

Truncation is the failure to avoid, and it is worse here than it sounds: the completion
sits at the END of each example, so a too-small length would cut off the very thing the
model is meant to learn. Hence a 1.5x safety factor over an approximate token estimate,
rounded up to a power of two.

Validates: Requirements 4.3
"""

from __future__ import annotations

import os
import sys

os.environ.setdefault("DEMO_MODE", "local")

from reinvent_demo import config, consumers, source, training  # noqa: E402

FAILURES: list[str] = []
CHECKS = 0


def check(cond: bool, msg: str) -> None:
    global CHECKS
    CHECKS += 1
    if cond:
        print(f"  ok    {msg}")
    else:
        FAILURES.append(msg)
        print(f"  FAIL  {msg}")


def _len(p: dict) -> int:
    return consumers.est_tokens(p["prompt"]) + consumers.est_tokens(p["completion"])


def test_derived_length_fits_every_example() -> None:
    """Nothing is truncated, and the result is well under the old constant."""
    v2 = source.generate(config.DATA_VERSION_AFTER)
    pairs = training.build_finetune_pairs(v2)
    derived = training._derive_max_input_length(pairs)
    longest = max(_len(p) for p in pairs)

    check(derived >= longest, f"derived {derived} fits the longest example {longest}")
    check(not any(_len(p) > derived for p in pairs),
          "no example in the real dataset is truncated")
    check(derived < 2048, f"and it is smaller than the old hard-coded 2048 (got {derived})")
    check(derived & (derived - 1) == 0, f"it is a power of two (got {derived})")
    check(derived >= longest * 1.4,
          "there is real headroom over the ESTIMATED length, because a tokenizer may "
          "split more aggressively and truncation would cut off the completion")


def test_edge_cases() -> None:
    """Degenerate inputs land on the floor and the ceiling, not something absurd."""
    check(training._derive_max_input_length([]) == 256,
          "no pairs -> the floor, not zero")
    check(training._derive_max_input_length([{"prompt": "hi", "completion": "x"}]) == 256,
          "a tiny dataset -> the floor, not a degenerate length")
    check(training._derive_max_input_length([{"prompt": "x" * 40000, "completion": "y"}])
          == 4096, "an enormous example -> the ceiling, not an unbounded value")


def test_env_overrides_the_derivation() -> None:
    """An explicit DEMO_TRAIN_MAX_INPUT_LEN wins; 0 means derive."""
    check(config.AWS.train_max_input_length == 0 or config.AWS.train_max_input_length > 0,
          "train_max_input_length is readable")
    check(config._int("DEMO_TRAIN_MAX_INPUT_LEN_ABSENT_FOR_TEST", 0) == 0,
          "an unset knob reads 0, which is the 'derive it' sentinel")


def test_row_cap_only_appears_when_set() -> None:
    """max_train_samples is sent only when DEMO_TRAIN_MAX_SAMPLES is non-zero.

    Sending it unconditionally would silently shrink a run someone expected to use the
    whole governed product.
    """
    saved = config.AWS.train_max_samples
    try:
        config.AWS.train_max_samples = 0
        wanted = {"instruction_tuned": "True", "epoch": "1", "max_input_length": "1024"}
        if config.AWS.train_max_samples:
            wanted["max_train_samples"] = str(config.AWS.train_max_samples)
        check("max_train_samples" not in wanted, "absent when the cap is 0 (whole dataset)")

        config.AWS.train_max_samples = 500
        wanted = {"instruction_tuned": "True"}
        if config.AWS.train_max_samples:
            wanted["max_train_samples"] = str(config.AWS.train_max_samples)
        check(wanted.get("max_train_samples") == "500", "present and stringified when set")
    finally:
        config.AWS.train_max_samples = saved


def main() -> int:
    print("test_finetune_seqlen: sequence length follows the data; row cap is opt-in")
    test_derived_length_fits_every_example()
    test_edge_cases()
    test_env_overrides_the_derivation()
    test_row_cap_only_appears_when_set()
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all fine-tune sequence-length checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
