"""Known rendering gaps against peewee 4.5.3, tracked until they are fixed.

Each entry maps a test id (relative to ``tests/``) to the gap it exercises.
``conftest.py`` turns them into ``xfail(strict=True)``: the suite stays green,
and a fix that makes one of these tests pass fails the run until its entry is
removed here. That is how each fix proves what it fixed.
"""

# Gap categories. Keep these in sync with the README TODO.
RUST_FALLBACK_CONSUMED = (
    "rust mode: when Rust consumes a one-shot iterator and then declines or "
    "raises, peewee's fallback render sees the iterator consumed (README TODO 14)"
)

_MATRIX_COLUMNS = ("name", "qty", "price", "created", "flag", "owner", "blob", "raw")

KNOWN_GAPS: dict[str, str] = {
    # zip() of (value, result) pairs yields 1-tuples: Rust reads the first one
    # and raises, peewee then renders the remaining (empty) branches instead
    # of raising ValueError itself. Same for zip() of insert fields.
    **{
        f"test_iterator_matrix.py::test_matrix_matches_peewee[zip-{col}-{pos}-rust]":
            RUST_FALLBACK_CONSUMED
        for col in _MATRIX_COLUMNS
        for pos in ("structural_case_branches", "structural_insert_fields")
    },
    "test_iterator_matrix.py::test_rust_fallback_after_consuming_a_generator":
        RUST_FALLBACK_CONSUMED,
}
