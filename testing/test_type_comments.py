from textwrap import dedent

import pytest

from testing.helpers import check_source, simplify_errors

TEST_CASES = (
    (
        dedent("""\
            def foo(a):
                # type: int -> None
                ...
            """),
        3,
        1,
    ),
    (
        dedent("""\
            def foo(
                a  # type: int
            ):
                ...
            """),
        3,
        1,
    ),
    (
        dedent("""\
            def foo(
                a  # type: int
            ):
                # type: (...) -> int
                ...
            """),
        4,
        2,
    ),
)


@pytest.mark.parametrize(("src", "n_errors", "n_ann402"), TEST_CASES)
def test_forbid_type_comments(src: str, n_errors: int, n_ann402: int) -> None:
    found_errors = list(check_source(src))
    assert len(found_errors) == n_errors

    assert sum("ANN402" in err[2] for err in found_errors) == n_ann402


MISPLACED_TYPE_COMMENTS = (
    (
        dedent("""\
            # class A():
            #     type: str

            def foo(a):
                ...
            """),
        4,
    ),
    (
        dedent("""\
            HEADER = (
                b"name"
                # type: 1 byte
                + b"0"
            )

            def foo(a):
                ...
            """),
        7,
    ),
)


@pytest.mark.parametrize(("src", "lineno"), MISPLACED_TYPE_COMMENTS)
def test_misplaced_type_comment(src: str, lineno: int) -> None:
    # These comments are a syntax error when parsing type comments, so the checker falls back to a
    # parse without them
    assert simplify_errors(check_source(src)) == [(lineno, "ANN001"), (lineno, "ANN201")]
