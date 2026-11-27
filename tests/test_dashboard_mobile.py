"""Static checks for the mobile dashboard layout regressions fixed here."""

from pathlib import Path

HTML = (
    Path(__file__).parent.parent
    / "UI"
    / "animated_tropebook_dashboard"
    / "code.html"
).read_text()


def test_only_one_mobile_bottom_nav():
    assert HTML.count('class="fixed bottom-0 left-0 w-full z-50 glass-panel md:hidden') == 1


def test_mobile_header_hides_secondary_controls():
    assert "relative hidden sm:block" in HTML
    assert "hidden sm:flex px-2 py-1 rounded-lg bg-accent-lavender/20" in HTML


def test_mobile_titles_can_wrap():
    assert "@media (max-width: 640px)" in HTML
    assert "white-space: normal !important" in HTML


def test_mobile_section_headers_wrap_instead_of_overflowing():
    assert "@media (max-width: 767px)" in HTML
    assert "main .flex.items-center.justify-between" in HTML
    assert "flex-wrap: wrap" in HTML


def test_mobile_quick_capture_stacks_controls():
    assert "flex flex-col sm:flex-row gap-2" in HTML
    assert "w-full sm:w-auto px-3 py-1 rounded-lg bg-accent-sky/20" in HTML
