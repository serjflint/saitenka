"""The in-deck expressions, and the generation that says when they last changed."""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator


class MinedSet:
    """One object, because membership and its generation are one fact.

    Every panel cached against this set keys on the generation, so a set that can be mutated
    without bumping it renders a stale ⊕. Writes go through `add`/`update`, which answer whether
    membership actually moved; there is no setter for the generation, because a caller that can
    report a change can report one that did not happen.

    Tooltip readers share one immutable snapshot per generation. The lock keeps publication
    and invalidation ordered under free threading.
    """

    __slots__ = ("_expressions", "_generation", "_lock", "_snapshot")

    def __init__(self, expressions: Iterable[str] = ()) -> None:
        self._expressions: set[str] = set(expressions)
        self._snapshot: frozenset[str] | None = None
        self._generation = 0
        self._lock = threading.Lock()

    @property
    def generation(self) -> int:
        return self._generation

    def add(self, expression: str) -> bool:
        """Record one expression as in-deck. True when it was not already."""
        return self.update((expression,))

    def update(self, expressions: Iterable[str]) -> bool:
        """Record many. True when at least one was new."""
        with self._lock:
            before = len(self._expressions)
            try:
                self._expressions.update(expressions)
            finally:
                # An iterable can fail after yielding new expressions.
                changed = len(self._expressions) != before
                if changed:
                    self._generation += 1
                    self._snapshot = None
            return changed

    def replace(self, expressions: Iterable[str]) -> bool:
        """Replace membership for a new authoritative target.

        The generation always advances: an equal expression set from another deck is still a
        different mining fact, and in-flight hover metadata must be refused.
        """
        with self._lock:
            replacement = set(expressions)
            changed = replacement != self._expressions
            self._expressions = replacement
            self._snapshot = None
            self._generation += 1
            return changed

    def snapshot(self) -> frozenset[str]:
        with self._lock:
            if self._snapshot is None:
                self._snapshot = frozenset(self._expressions)
            return self._snapshot

    def __contains__(self, expression: object) -> bool:
        return expression in self._expressions

    def __iter__(self) -> Iterator[str]:
        return iter(self.snapshot())

    def __len__(self) -> int:
        return len(self._expressions)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, MinedSet):
            return self._expressions == other._expressions
        if isinstance(other, frozenset | set):
            return self._expressions == other
        return NotImplemented

    __hash__ = None  # type: ignore[assignment]  # mutable, like the set it replaces

    def __repr__(self) -> str:
        return f"MinedSet({sorted(self._expressions)!r}, generation={self._generation})"
