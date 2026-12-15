import pytest

from collective_board.errors import CollectiveError
from collective_board.validation import normalize_resource, overlaps, parse_cents


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        (("file", "src/a.py"), ("file", "src/a.py"), True),
        (("directory", "src"), ("file", "src/a.py"), True),
        (("directory", "src/api"), ("directory", "src"), True),
        (("directory", "src"), ("directory", "src-old"), False),
        (("component", "billing"), ("directory", "billing"), False),
    ],
)
def test_overlap_matrix(left, right, expected):
    assert overlaps(*left, *right) is expected


def test_path_normalization_and_rejection():
    assert normalize_resource({"scope": "file", "target": "src//./a_%25.py"}) == (
        "file",
        "src/a_%25.py",
    )
    with pytest.raises(CollectiveError):
        normalize_resource({"scope": "directory", "target": "../src"})


def test_exact_money():
    assert parse_cents("1.23") == 123
    with pytest.raises(CollectiveError):
        parse_cents("1.234")
