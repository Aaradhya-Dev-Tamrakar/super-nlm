from tests.frontend_helpers import FRONTEND_DIR


def test_animated_logo_matches_static_logo():
    """logo-animated.svg copies the artwork of logo.svg, so recolouring or reshaping one must change both."""

    def artwork(name: str) -> str:
        svg = (FRONTEND_DIR / name).read_text(encoding="utf-8")
        return svg[svg.index("<defs>") :].replace(' pathLength="1"', "").strip()

    assert artwork("logo-animated.svg") == artwork("logo.svg")
