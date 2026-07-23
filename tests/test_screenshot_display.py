from ai_team.orchestrator import _screenshot_post_indices
from ai_team.settings import Settings


def test_default_screenshot_display_is_summary():
    assert Settings(DATABASE_URL="", CONFIG_PATH="config/default").ai_team_screenshot_display == "summary"


def test_summary_posts_one_tile_per_viewport():
    # desktop captured as 3 tiles, mobile as 2 -> summary keeps the first of each
    labels = ["desktop", "desktop", "desktop", "mobile", "mobile"]
    assert _screenshot_post_indices(labels, "summary") == {0, 3}


def test_summary_collapses_section_labelled_tiles():
    # real labels are "{viewport}-{section}" - summary must collapse on viewport,
    # not the full label (the bug: every label was unique so nothing hid).
    labels = ["desktop-top", "desktop-middle", "desktop-bottom", "mobile-top", "mobile-bottom"]
    assert _screenshot_post_indices(labels, "summary") == {0, 3}
    assert _screenshot_post_indices(labels, "inline") == {0, 1, 2, 3, 4}
    assert _screenshot_post_indices(labels, "off") == set()


def test_inline_posts_every_tile():
    labels = ["desktop", "desktop", "mobile"]
    assert _screenshot_post_indices(labels, "inline") == {0, 1, 2}


def test_off_posts_nothing():
    assert _screenshot_post_indices(["desktop", "mobile"], "off") == set()


def test_unknown_mode_falls_back_to_summary():
    labels = ["desktop", "desktop", "mobile"]
    assert _screenshot_post_indices(labels, "weird") == {0, 2}
