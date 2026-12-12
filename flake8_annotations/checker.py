from __future__ import annotations

import io
import re
import tokenize
import typing as t
from argparse import Namespace
from collections import abc
from functools import lru_cache

from flake8.options.manager import OptionManager

from flake8_annotations import __version__, enums, error_codes
from flake8_annotations.ast_walker import Argument, Function, FunctionVisitor, ast

FORMATTED_ERROR = tuple[int, int, str, type[t.Any]]

_DEFAULT_DISPATCH_DECORATORS = [
    "singledispatch",
    "singledispatchmethod",
]

_DEFAULT_OVERLOAD_DECORATORS = [
    "overload",
]

# Disable opinionated warnings by default
_DISABLED_BY_DEFAULT = (
    "ANN401",
    "ANN402",
)


class TypeHintChecker:
    """Top level checker for linting the presence of type hints in function definitions."""

    name = "flake8-annotations"
    version = __version__

    def __init__(self, tree: ast.Module | None, lines: list[str]):
        # Request `tree` in order to ensure flake8 will run the plugin, even though we don't use it
        # Request `lines` here and join to allow for correct handling of input from stdin
        self.lines = lines

        src = "".join(lines)  # flake8 doesn't strip newlines
        try:
            # Type ignores are provided by ast at the module level & we'll need them later when
            # deciding whether or not to emit errors for a given function
            self.tree = ast.parse(src, type_comments=True)
            self._type_ignore_lineno = {ti.lineno for ti in self.tree.type_ignores}
        except SyntaxError:
            # ast raises a syntax error when encountering a comment that looks like a type comment
            # where none can go, e.g. `#     type: str` in commented out code. Parsing with
            # `type_comments=False` resolves the issue but then provides no type comments/ignores,
            # so we locate type ignores ourselves.
            #
            # Tokenizing only in the fallback case avoids the overhead of requesting from flake8,
            # which would then be tokenizing every source file
            self.tree = ast.parse(src)
            self._type_ignore_lineno = _find_type_ignores(src)

        # Module-level ignores are only considered when provided as the sole contents of the first
        # line of the module. Since ast only provides the line number of a type ignore comment, a
        # comment-only first line ensures that the ignore isn't trailing a function definition
        first_line = lines[0].strip() if lines else ""
        self._has_module_level_type_ignore = (1 in self._type_ignore_lineno) and (
            first_line.startswith("#")
        )
        self._has_mypy_ignore_errors = first_line == "# mypy: ignore-errors"

        # Set by flake8's config parser
        self.suppress_none_returning: bool
        self.suppress_dummy_args: bool
        self.allow_untyped_defs: bool
        self.allow_untyped_nested: bool
        self.mypy_init_return: bool
        self.allow_star_arg_any: bool
        self.respect_type_ignore: bool
        self.dispatch_decorators: set[str]
        self.overload_decorators: set[str]

    def run(self) -> abc.Generator[FORMATTED_ERROR, None, None]:
        """
        This method is called by flake8 to perform the actual check(s) on the source code.

        This should yield tuples with the following information:
          (line number, column number, message, checker type)
        """
        visitor = FunctionVisitor(self.lines)
        visitor.visit(self.tree)

        # Iterate over the arguments with missing type hints, by function, and yield linting errors
        # to flake8
        #
        # Flake8 handles all noqa and error code ignore configurations after the error is yielded
        #
        # Each function is paired with the one preceding it, which is needed to identify the closing
        # definition of a series of `typing.overload` decorated functions.
        functions = visitor.function_definitions
        for previous_function, function in zip([None, *functions], functions, strict=False):
            if function.has_type_comment:
                yield error_codes.ANN402.from_function(function).to_flake8()

            if function.is_dynamically_typed():
                if self.allow_untyped_defs:
                    # Skip yielding errors from dynamically typed functions
                    continue
                elif function.is_nested and self.allow_untyped_nested:
                    # Skip yielding errors from dynamically typed nested functions
                    continue

            # Skip yielding errors for configured dispatch functions, such as (by default)
            # `functools.singledispatch` and `functools.singledispatchmethod`
            if function.has_decorator(self.dispatch_decorators):
                continue

            # Iterate over the annotated args to look for opinionated warnings
            annotated_args = function.get_annotated_arguments()
            for arg in annotated_args:
                if arg.is_dynamically_typed:
                    if self.allow_star_arg_any and arg.annotation_type in {
                        enums.AnnotationType.VARARG,
                        enums.AnnotationType.KWARG,
                    }:
                        continue

                    yield error_codes.ANN401.from_argument(arg).to_flake8()

            # Before we iterate over the function's missing annotations, check to see if it's the
            # closing function def in a series of `typing.overload` decorated functions. Per the
            # `typing` module documentation, this must immediately follow the series, so only the
            # preceding function needs to be considered.
            if (
                previous_function is not None
                and previous_function.name == function.name
                and previous_function.has_decorator(self.overload_decorators)
                and not function.has_decorator(self.overload_decorators)
            ):
                continue

            # Optionally respect a type: ignore comment
            # These are considered at the function level & tags are not considered
            if self.respect_type_ignore:
                if function.lineno in self._type_ignore_lineno:
                    # function-level ignore
                    continue
                elif self._has_module_level_type_ignore or (
                    self._has_mypy_ignore_errors
                ):  # pragma: no branch
                    # module-level ignore
                    # lineno from ast is 1-indexed
                    continue

            # Yield explicit errors for arguments that are missing annotations
            for arg in function.get_missed_annotations():
                # Check for type comments here since we're not considering them as typed args
                if arg.has_type_comment:
                    yield error_codes.ANN402.from_argument(arg).to_flake8()

                if arg.argname == "return":
                    # return annotations have multiple possible short-circuit paths
                    if self.suppress_none_returning:
                        # Skip yielding return errors if the function has only `None` returns
                        # This includes the case of no returns.
                        if function.has_only_none_returns:
                            continue
                    if self.mypy_init_return:
                        # Skip yielding return errors for `__init__` if at least one argument is
                        # annotated
                        if function.is_class_method and function.name == "__init__":
                            # If we've gotten here, then our annotated args won't contain "return"
                            # since we're in a logic check for missing "return". So if our annotated
                            # are non-empty, then __init__ has at least one annotated argument
                            if annotated_args:
                                continue

                # If the `--suppress-dummy-args` flag is `True`, skip yielding errors for any
                # arguments named `_`
                if arg.argname == "_" and self.suppress_dummy_args:
                    continue

                yield classify_error(function, arg).to_flake8()

    @classmethod
    def add_options(cls, parser: OptionManager) -> None:  # pragma: no cover
        """Add custom configuration option(s) to flake8."""
        parser.extend_default_ignore(_DISABLED_BY_DEFAULT)

        parser.add_option(
            "--suppress-none-returning",
            default=False,
            action="store_true",
            parse_from_config=True,
            help=(
                "Suppress ANN200-level errors for functions that contain no return statement or "
                "contain only bare return statements. (Default: %(default)s)"
            ),
        )

        parser.add_option(
            "--suppress-dummy-args",
            default=False,
            action="store_true",
            parse_from_config=True,
            help="Suppress ANN000-level errors for dummy arguments, defined as '_'. (Default: %(default)s)",  # noqa: E501
        )

        parser.add_option(
            "--allow-untyped-defs",
            default=False,
            action="store_true",
            parse_from_config=True,
            help="Suppress all errors for dynamically typed functions. (Default: %(default)s)",
        )

        parser.add_option(
            "--allow-untyped-nested",
            default=False,
            action="store_true",
            parse_from_config=True,
            help="Suppress all errors for dynamically typed nested functions. (Default: %(default)s)",  # noqa: E501
        )

        parser.add_option(
            "--mypy-init-return",
            default=False,
            action="store_true",
            parse_from_config=True,
            help=(
                "Allow omission of a return type hint for __init__ if at least one argument is "
                "annotated. (Default: %(default)s)"
            ),
        )

        parser.add_option(
            "--dispatch-decorators",
            default=_DEFAULT_DISPATCH_DECORATORS,
            action="store",
            type=str,
            parse_from_config=True,
            comma_separated_list=True,
            help=(
                "Comma-separated list of decorators flake8-annotations should consider as dispatch "
                "decorators. (Default: %(default)s)"
            ),
        )

        parser.add_option(
            "--overload-decorators",
            default=_DEFAULT_OVERLOAD_DECORATORS,
            action="store",
            type=str,
            parse_from_config=True,
            comma_separated_list=True,
            help=(
                "Comma-separated list of decorators flake8-annotations should consider as "
                "typing.overload decorators. (Default: %(default)s)"
            ),
        )

        parser.add_option(
            "--allow-star-arg-any",
            default=False,
            action="store_true",
            parse_from_config=True,
            help="Suppress ANN401 for dynamically typed *args and **kwargs. (Default: %(default)s)",
        )

        parser.add_option(
            "--respect-type-ignore",
            default=False,
            action="store_true",
            parse_from_config=True,
            help=(
                "Suppress errors for functions annotated with a 'type: ignore' comment. (Default: "
                "%(default)s)"
            ),
        )

    @classmethod
    def parse_options(cls, options: Namespace) -> None:  # pragma: no cover
        """Parse the custom configuration options given to flake8."""
        cls.suppress_none_returning = options.suppress_none_returning
        cls.suppress_dummy_args = options.suppress_dummy_args
        cls.allow_untyped_defs = options.allow_untyped_defs
        cls.allow_untyped_nested = options.allow_untyped_nested
        cls.mypy_init_return = options.mypy_init_return
        cls.allow_star_arg_any = options.allow_star_arg_any
        cls.respect_type_ignore = options.respect_type_ignore

        # Store decorator lists as sets for easier lookup
        cls.dispatch_decorators = set(options.dispatch_decorators)
        cls.overload_decorators = set(options.overload_decorators)


# Adapted from CPython's lexer, see: type_comment_prefix in Parser/lexer/lexer.c
# `#`, optional whitespace, `type:`, optional whitespace, `ignore`, then the end of the comment or
# an ASCII non-alphanumeric character
_TYPE_IGNORE_RE = re.compile(r"#[ \t]*type:[ \t]*ignore(?![0-9A-Za-z]|[^\x00-\x7f])")


def _find_type_ignores(src: str) -> set[int]:
    """Return the line numbers of the `# type: ignore` comments in the provided source."""
    return {
        tok.start[0]
        for tok in tokenize.generate_tokens(io.StringIO(src).readline)
        if tok.type == tokenize.COMMENT and _TYPE_IGNORE_RE.match(tok.string)
    }


def classify_error(function: Function, arg: Argument) -> error_codes.Error:
    """
    Classify the missing type annotation based on the Function & Argument metadata.

    For the currently defined rules & program flow, the assumption can be made that an argument
    passed to this method will match a linting error, and will only match a single linting error

    This function provides an initial classification, then passes relevant attributes to cached
    helper function(s).
    """
    # Check for return type
    # All return "arguments" have an explicitly defined name "return"
    if arg.argname == "return":
        error_code = _return_error_classifier(
            function.is_class_method, function.class_decorator_type, function.function_type
        )
    else:
        # Otherwise, classify function argument error
        is_first_arg = arg == function.args[0]
        error_code = _argument_error_classifier(
            function.is_class_method,
            is_first_arg,
            function.class_decorator_type,
            arg.annotation_type,
        )

    return error_code.from_argument(arg)


@lru_cache
def _return_error_classifier(
    is_class_method: bool,
    class_decorator_type: enums.ClassDecoratorType,
    function_type: enums.FunctionType,
) -> type[error_codes.Error]:
    """Classify return type annotation error."""
    # Decorated class methods (@classmethod, @staticmethod) have a higher priority than the rest
    if is_class_method:
        if class_decorator_type == enums.ClassDecoratorType.CLASSMETHOD:
            return error_codes.ANN206
        elif class_decorator_type == enums.ClassDecoratorType.STATICMETHOD:
            return error_codes.ANN205

    if function_type == enums.FunctionType.SPECIAL:
        return error_codes.ANN204
    elif function_type == enums.FunctionType.PRIVATE:
        return error_codes.ANN203
    elif function_type == enums.FunctionType.PROTECTED:
        return error_codes.ANN202
    else:
        return error_codes.ANN201


@lru_cache
def _argument_error_classifier(
    is_class_method: bool,
    is_first_arg: bool,
    class_decorator_type: enums.ClassDecoratorType,
    annotation_type: enums.AnnotationType,
) -> type[error_codes.Error]:
    """Classify argument type annotation error."""
    # Check for regular class methods and @classmethod, @staticmethod is deferred to final check
    if is_class_method:
        # The first function argument here would be an instance of self or class
        if is_first_arg:
            if class_decorator_type == enums.ClassDecoratorType.CLASSMETHOD:
                return error_codes.ANN102
            elif class_decorator_type != enums.ClassDecoratorType.STATICMETHOD:
                # Regular class method
                return error_codes.ANN101

    # Check for remaining codes
    if annotation_type == enums.AnnotationType.KWARG:
        return error_codes.ANN003
    elif annotation_type == enums.AnnotationType.VARARG:
        return error_codes.ANN002
    else:
        # Combine POSONLYARG, ARG, and KWONLYARGS
        return error_codes.ANN001
