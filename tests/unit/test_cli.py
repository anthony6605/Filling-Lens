import pytest

from filinglens.cli import build_parser


@pytest.mark.parametrize(
    "argv", [["init"], ["db", "migrate"], ["storage", "init"], ["config", "show"]]
)
def test_commands_parse(argv):
    args = build_parser().parse_args(argv)
    assert callable(args.func)
