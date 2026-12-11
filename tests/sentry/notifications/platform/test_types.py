import pytest

from sentry.notifications.platform.types import join_rendered_text


@pytest.mark.parametrize(
    ("texts", "expected"),
    [
        (["Release", "`v1`", "deployed"], "Release `v1` deployed"),
        (["first", "\n", "second"], "first\nsecond"),
        (["\n", "first", "\n"], "\nfirst\n"),
        (["message", "(", "<url|#1>", ")", "·", "author"], "message (<url|#1>) · author"),
        (["a (b", "c) d"], "a (b c) d"),
    ],
)
def test_join_rendered_text(texts: list[str], expected: str) -> None:
    assert join_rendered_text(texts) == expected


def test_join_rendered_text_with_html_line_breaks() -> None:
    assert join_rendered_text(["first", "<br>", "second"], line_break="<br>") == "first<br>second"
