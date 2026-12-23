"""The grammar of `when:` and edge conditions, parsed once for `dop validate` and the engine.

```
condition := clauses ("or" clauses)*
clauses   := clause ("and" clause)*
clause    := "not"* value [("==" | "!=" | "in") value]
value     := quoted string | integer | true | false | none | dotted name
```

Text outside the grammar raises `ConditionError`; no condition evaluates to a constant because part of
it was not understood.
"""

from __future__ import annotations

import re
from typing import Literal, NamedTuple

Operator = Literal["==", "!=", "in"]

_TOKEN = re.compile(
    r"""\s*(?:(?P<string>'[^']*'|"[^"]*")|(?P<int>-?\d+(?![\w.]))|(?P<op>==|!=)|(?P<word>[^\W\d][\w.-]*))"""
)
_KEYWORDS = frozenset({"and", "or", "not", "in"})
_CONSTANTS: dict[str, bool | None] = {"true": True, "false": False, "none": None}
_GRAMMAR = "a condition holds names, quoted strings, integers, true, false, none, ==, !=, in, not, and, or"


class ConditionError(ValueError):
    """A condition holds text outside the grammar."""


class Value(NamedTuple):
    """One side of a clause: a `name` to look up, or a literal."""

    name: str | None
    literal: str | int | bool | None = None


class Clause(NamedTuple):
    negated: bool
    left: Value
    op: Operator | None = None
    right: Value | None = None


class _Token(NamedTuple):
    kind: str
    text: str


def _tokens(expr: str) -> list[_Token]:
    out: list[_Token] = []
    pos, end = 0, len(expr.rstrip())
    while pos < end:
        match = _TOKEN.match(expr, pos)
        if match is None or match.lastgroup is None:
            rest = expr[pos:].strip()
            if rest[0] in "()":
                raise ConditionError(
                    "holds a parenthesis; conditions have no grouping, and `and` binds tighter than `or`: "
                    "write `a and b or a and c` for `a and (b or c)`"
                )
            raise ConditionError(f"cannot be read at `{rest}`: {_GRAMMAR}")
        text = match.group(match.lastgroup)
        kind = "keyword" if match.lastgroup == "word" and text in _KEYWORDS else match.lastgroup
        out.append(_Token(kind, text))
        pos = match.end()
    return out


class _Parser:
    def __init__(self, tokens: list[_Token]) -> None:
        self.tokens = tokens
        self.pos = 0

    def peek(self) -> str | None:
        """The next token when it is an operator or keyword, else None."""
        if self.pos < len(self.tokens) and self.tokens[self.pos].kind in {"op", "keyword"}:
            return self.tokens[self.pos].text
        return None

    def take(self, text: str) -> bool:
        if self.peek() != text:
            return False
        self.pos += 1
        return True

    def value(self) -> Value:
        if self.pos >= len(self.tokens):
            raise ConditionError(f"ends where a value is expected: {_GRAMMAR}")
        kind, text = self.tokens[self.pos]
        self.pos += 1
        if kind == "string":
            return Value(None, text[1:-1])
        if kind == "int":
            return Value(None, int(text))
        if kind == "word":
            if text.lower() in _CONSTANTS:
                return Value(None, _CONSTANTS[text.lower()])
            return Value(text)
        raise ConditionError(f"holds `{text}` where a value is expected: {_GRAMMAR}")

    def clause(self) -> Clause:
        negated = False
        while self.take("not"):
            negated = not negated
        left = self.value()
        ops: tuple[Operator, ...] = ("==", "!=", "in")
        for op in ops:
            if self.take(op):
                return Clause(negated, left, op, self.value())
        return Clause(negated, left)

    def condition(self) -> list[list[Clause]]:
        parts = [[self.clause()]]
        while self.pos < len(self.tokens):
            if self.take("and"):
                parts[-1].append(self.clause())
            elif self.take("or"):
                parts.append([self.clause()])
            else:
                found = self.tokens[self.pos].text
                hint = "; write `not a in b` for `a not in b`" if found == "not" else ""
                raise ConditionError(f"holds `{found}` where `and`, `or` or the end is expected{hint}: {_GRAMMAR}")
        return parts


def parse_condition(expr: str | None) -> list[list[Clause]]:
    """`expr` as its `or` parts, each a list of `and` clauses; an empty condition has no parts.

    Raises:
        ConditionError: `expr` holds text outside the grammar.
    """
    if not expr or not expr.strip():
        return []
    return _Parser(_tokens(expr)).condition()


def condition_names(expr: str | None) -> set[str]:
    """The names `expr` looks up.

    Raises:
        ConditionError: `expr` holds text outside the grammar.
    """
    return {
        value.name
        for clauses in parse_condition(expr)
        for clause in clauses
        for value in (clause.left, clause.right)
        if value is not None and value.name is not None
    }
