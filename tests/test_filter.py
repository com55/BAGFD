"""
Unit tests for bagfd.filter — no network required.
"""
import pytest

from bagfd.filter import AnyFilter, FileFilter


class TestFileFilterAutoDetect:
    def test_glob_star(self):
        assert FileFilter.auto_detect('*.bundle') == 'glob'

    def test_glob_question(self):
        assert FileFilter.auto_detect('file?.txt') == 'glob'

    def test_glob_bracket(self):
        assert FileFilter.auto_detect('file[0-9].txt') == 'glob'

    def test_regex_caret(self):
        assert FileFilter.auto_detect('^ch') == 'regex'

    def test_regex_dollar(self):
        assert FileFilter.auto_detect('bundle$') == 'regex'

    def test_regex_backslash(self):
        assert FileFilter.auto_detect('\\d+') == 'regex'

    def test_regex_plus(self):
        assert FileFilter.auto_detect('ch+') == 'regex'

    def test_regex_pipe(self):
        assert FileFilter.auto_detect('a|b') == 'regex'

    def test_regex_paren(self):
        assert FileFilter.auto_detect('(abc)') == 'regex'

    def test_contains_fallback(self):
        assert FileFilter.auto_detect('ch0230') == 'contains'


class TestFileFilterMatches:
    def test_glob(self):
        f = FileFilter('*.bundle', 'glob')
        assert f.matches('foo.bundle')
        assert not f.matches('foo.txt')

    def test_glob_auto(self):
        f = FileFilter('*.bundle')
        assert f.matches('foo.bundle')

    def test_regex(self):
        f = FileFilter('^ch\\d+', 'regex')
        assert f.matches('ch0230_something')
        assert not f.matches('Image_ch0230')

    def test_regex_auto(self):
        f = FileFilter('^ch\\d+')
        assert f.matches('ch0230_foo')

    def test_contains(self):
        f = FileFilter('ch0230', 'contains')
        assert f.matches('Image_ch0230_HD')
        assert not f.matches('ch0231')

    def test_contains_auto(self):
        f = FileFilter('ch0230')
        assert f.matches('ch0230_foo.bundle')

    def test_starts_with(self):
        f = FileFilter('Image_', 'starts_with')
        assert f.matches('Image_CueSheet_001')
        assert not f.matches('ch0230_Image_')

    def test_ends_with(self):
        f = FileFilter('.bundle', 'ends_with')
        assert f.matches('foo.bundle')
        assert not f.matches('foo.bundle.bak')


class TestFileFilterMatchCase:
    CASES = [
        ('glob', '*.BUNDLE', 'foo.bundle'),
        ('regex', '^CH\\d+', 'ch0230_foo'),
        ('contains', 'IMAGE', 'ui_image_hd'),
        ('starts_with', 'IMAGE_', 'image_cue'),
        ('ends_with', '.BUNDLE', 'foo.bundle'),
    ]

    def test_ignores_case_by_default(self):
        for method, pattern, name in self.CASES:
            assert FileFilter(pattern, method).matches(name), method

    def test_match_case_requires_exact_case(self):
        for method, pattern, name in self.CASES:
            f = FileFilter(pattern, method, match_case=True)
            assert not f.matches(name), method
            assert f.matches(_recase(method, pattern)), method

    def test_glob_character_class_ignores_case(self):
        assert FileFilter('ch[A-Z]*', 'glob').matches('chx1')
        assert not FileFilter('ch[A-Z]*', 'glob', match_case=True).matches('chx1')


def _recase(method, pattern):
    """A name that matches ``pattern`` exactly, for the match_case=True check."""
    return {
        'glob': 'foo.BUNDLE',
        'regex': 'CH0230_foo',
        'contains': 'ui_IMAGE_hd',
        'starts_with': 'IMAGE_cue',
        'ends_with': 'foo.BUNDLE',
    }[method]


_NAMES = [
    "assets-ch0230-textures_assets_all_1.bundle",
    "assets-CH0230-meshes_assets_all_2.bundle",
    "assets-ch0999-textures_assets_all_3.bundle",
    "x[1].bundle",
    "x1.bundle",
    "a.b+c.bundle",
    "multi\nline.bundle",
    "ch0230.txt",
]


class TestAnyFilter:
    @pytest.mark.parametrize("match_case", [False, True])
    @pytest.mark.parametrize("patterns", [
        ["*ch0230*.bundle"],
        ["*ch0230*.bundle", "*CH0999*.bundle", "x?.bundle"],
        ["x[1].bundle", "x[[]1].bundle", "a.b+c.*", "multi*.bundle"],
        ["*0230*", "ch0999", "^assets-.*_3\\.bundle$"],
    ])
    def test_same_result_as_checking_each_filter(self, patterns, match_case):
        filters = [FileFilter(p, match_case=match_case) for p in patterns]
        combined = AnyFilter(filters)
        assert [combined.matches(n) for n in _NAMES] == [
            any(f.matches(n) for f in filters) for n in _NAMES
        ]

    def test_filters_with_different_case_rules_keep_their_own(self):
        filters = [FileFilter("*CH0230*"), FileFilter("*CH0999*", match_case=True)]
        combined = AnyFilter(filters)
        assert combined.matches("a-ch0230.bundle")
        assert not combined.matches("a-ch0999.bundle")

    def test_glob_list_does_not_call_each_filter_per_name(self, monkeypatch):
        filters = [FileFilter("*ch0230*"), FileFilter("*ch0999*")]
        combined = AnyFilter(filters)

        def fail(self, name):
            raise AssertionError("per-filter loop used")

        monkeypatch.setattr(FileFilter, "matches", fail)
        assert combined.matches("a-ch0999.bundle")
        assert not combined.matches("a-ch0001.bundle")
