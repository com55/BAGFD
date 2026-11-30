"""Filename matching for game-file queries.

`FileFilter` wraps a single pattern + matching strategy. The strategy is one of
`FilterMethod` (defined in `bagfd.enums`); passing `FilterMethod.AUTO` (the
default) inspects the pattern and picks `GLOB`, `REGEX`, or `CONTAINS`
automatically.

`FilterMethod` is a `StrEnum`, so a plain string such as ``"glob"`` is accepted
anywhere a `FilterMethod` is — they compare equal.
"""
import fnmatch
import re

from .enums import FilterMethod


class FileFilter:
    """A compiled filename matcher.

    Args:
        pattern: The pattern to match filenames against.
        filter_method: Matching strategy. ``FilterMethod.AUTO`` (default) picks
            a concrete method from the pattern's characters.
        match_case: If True, letter case must match exactly. The default
            (False) ignores case for every method, on every OS.
    """

    def __init__(
        self,
        pattern: str,
        filter_method: FilterMethod = FilterMethod.AUTO,
        match_case: bool = False,
    ):
        if filter_method == FilterMethod.AUTO:
            filter_method = self.auto_detect(pattern)
        self.pattern = pattern
        # Normalise a bare string ("glob") into the enum so `matches` can compare
        # against FilterMethod members reliably.
        self.filter_method = FilterMethod(filter_method)
        self.match_case = match_case
        # Globs are compiled once; matching runs over whole catalogs.
        # fnmatchcase semantics: plain fnmatch folds case on Windows only.
        self._glob: re.Pattern[str] | None = None
        if self.filter_method == FilterMethod.GLOB:
            self._glob = re.compile(
                fnmatch.translate(pattern if match_case else pattern.lower())
            )

    def matches(self, name: str) -> bool:
        """Return True if ``name`` matches this filter."""
        pattern = self.pattern
        if self.filter_method == FilterMethod.REGEX:
            flags = 0 if self.match_case else re.IGNORECASE
            return bool(re.search(pattern, name, flags))
        if not self.match_case:
            name, pattern = name.lower(), pattern.lower()
        if self._glob is not None:
            return self._glob.match(name) is not None
        elif self.filter_method == FilterMethod.STARTS_WITH:
            return name.startswith(pattern)
        elif self.filter_method == FilterMethod.ENDS_WITH:
            return name.endswith(pattern)
        else:  # FilterMethod.CONTAINS
            return pattern in name

    @staticmethod
    def auto_detect(pattern: str) -> FilterMethod:
        """Guess a matching strategy from the characters in ``pattern``.

        Glob metacharacters win first, then regex metacharacters, otherwise the
        pattern is treated as a plain substring.
        """
        if any(c in pattern for c in ('*', '?', '[')):
            return FilterMethod.GLOB
        if any(c in pattern for c in ('^', '$', '\\', '+', '|', '(')):
            return FilterMethod.REGEX
        return FilterMethod.CONTAINS


class AnyFilter:
    """Match a name against any of several filters.

    When every filter is a glob with the same case rule, they are combined into
    one regular expression so each name is tested once. Otherwise the filters
    are tried one by one (user regexes can't safely be joined).

    Args:
        filters: The filters to combine.
    """

    def __init__(self, filters: list[FileFilter]):
        self._filters = list(filters)
        self._combined: re.Pattern[str] | None = None
        self._match_case = False
        globs = [f._glob for f in self._filters]
        case_rules = {f.match_case for f in self._filters}
        if len(case_rules) == 1 and all(g is not None for g in globs):
            self._combined = re.compile("|".join(g.pattern for g in globs))
            self._match_case = case_rules.pop()

    def matches(self, name: str) -> bool:
        """Return True if ``name`` matches at least one filter."""
        if self._combined is None:
            return any(f.matches(name) for f in self._filters)
        if not self._match_case:
            name = name.lower()
        return self._combined.match(name) is not None


class NameSet:
    """Match exactly the given names."""

    def __init__(self, names: set[str]):
        self._names = names

    def matches(self, name: str) -> bool:
        """Return True if ``name`` is one of the names."""
        return name in self._names
