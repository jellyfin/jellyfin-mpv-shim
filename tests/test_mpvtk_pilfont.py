"""Script detection + font selection for text baked into bitmaps.

Pillow does no font fallback, so the wrong face renders CJK as tofu. These
tests pin the script classifier (which is what picks the face); which
concrete font file gets loaded is a property of the host, so we only assert
that *something* usable comes back.
"""

# Run as a script, this is what puts the repo root on sys.path -- without
# it `jellyfin_mpv_shim` resolves to whatever is pip-installed. A no-op
# under `discover`; tests/test_module_paths.py is the guard.
if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))

import os
import unittest

from jellyfin_mpv_shim.mpvtk import pilfont

#: One character per script bucket, and one string per bucket to draw.
#:
#: Shared because two tests need it and both used to key a dict inline --
#: which meant adding a script to `_CANDIDATES` made one of them call
#: ``getmask(None)`` and raise something unrelated to what it tests.
#: `test_every_bucket_has_a_sample` turns that into a stated requirement.
SCRIPT_SAMPLE = {
    "latin": ("A", "Blade Runner 2049"),
    "cjk": ("\u4e00", "\u83b2\u82b1\u7535\u89c6\u5267"),
    "hebrew": ("\u05d0", "\u05e9\u05dc\u05d5\u05dd"),
    "arabic": ("\u0645", "\u0645\u0633\u0644\u0633\u0644"),
    "devanagari": ("\u0939", "\u0939\u093f\u0928\u094d\u0926\u0940"),
    "thai": ("\u0e01", "\u0e44\u0e17\u0e22"),
    "indic": ("\u0995", "\u0ba4\u0bae\u0bbf\u0bb4\u0bcd"),
    "lao": ("\u0e81", "\u0ea5\u0eb2\u0ea7"),
    "tibetan": ("\u0f40", "\u0f56\u0f7c\u0f51"),
    "myanmar": ("\u1000", "\u1019\u103c\u1014\u103a"),
    "georgian": ("\u10d0", "\u10e5\u10d0\u10e0\u10d7"),
    "ethiopic": ("\u1200", "\u12a0\u1218\u122d\u129b"),
    "cherokee": ("\u13a0", "\u13e3\u13b3\u13a9"),
    "khmer": ("\u1780", "\u1781\u17d2\u1798\u17c2\u179a"),
    "mongolian": ("\u1826", "\u182e\u1823\u1829\u182d"),
    "symbol": ("\u2605", "\u2605\u2713"),
    "emoji": ("\U0001f3ac", "\U0001f3ac"),
}

#: Characters used only to ask a face "can you draw ANYTHING?".
#:
#: One per bucket is not enough for `indic`, which nine Noto faces share and
#: each of which covers exactly one of the scripts -- measured:
#: `NotoSansGurmukhi` draws Gurmukhi and none of the other eight. So the
#: alphabet is per *script*, not per bucket.
PROBE_ALPHABET = (
    "".join(ch for ch, _text in SCRIPT_SAMPLE.values())
    + "\u0995\u0a15\u0a95\u0b15\u0b95\u0c15\u0c95\u0d15\u0d9a")


class TestScriptOf(unittest.TestCase):
    def test_ascii_is_latin(self):
        self.assertEqual(pilfont.script_of("Blade Runner 2049"), "latin")

    def test_accents_and_cyrillic_stay_latin(self):
        # DejaVu covers these, so they must not pull in a CJK face.
        self.assertEqual(pilfont.script_of("Amélie"), "latin")
        self.assertEqual(pilfont.script_of("Иван"), "latin")

    def test_japanese_and_korean_are_cjk(self):
        self.assertEqual(pilfont.script_of("進撃の巨人"), "cjk")
        self.assertEqual(pilfont.script_of("ハウルの動く城"), "cjk")
        self.assertEqual(pilfont.script_of("오징어 게임"), "cjk")

    def test_mixed_string_follows_the_first_non_latin_char(self):
        self.assertEqual(pilfont.script_of("進撃の巨人 (2013)"), "cjk")

    def test_other_scripts(self):
        self.assertEqual(pilfont.script_of("مسلسل"), "arabic")
        self.assertEqual(pilfont.script_of("ภาพยนตร์"), "thai")

    def test_empty_is_latin(self):
        self.assertEqual(pilfont.script_of(""), "latin")
        self.assertEqual(pilfont.script_of(None), "latin")


class TestFontFor(unittest.TestCase):
    def test_returns_a_font_and_caches_it(self):
        a = pilfont.font_for("Hello", 20)
        b = pilfont.font_for("Goodbye", 20)
        self.assertIsNotNone(a)
        self.assertIs(a, b)          # same script+size -> same cached face

    def test_cjk_request_never_raises(self):
        # Falls back to the Latin face (tofu) rather than blowing up when no
        # CJK font is installed.
        self.assertIsNotNone(pilfont.font_for("進撃", 20))

    def test_size_is_part_of_the_key(self):
        self.assertIsNot(pilfont.font_for("Hi", 20), pilfont.font_for("Hi", 30))


class TestRuns(unittest.TestCase):
    """Splitting a string into the faces it needs.

    The bug this exists for: a face named for a script is very often a face
    for *only* that script. Measured against the fonts on a plain Debian box,
    DroidSansFallback (the CJK face you land on without Noto CJK installed),
    NotoSansThai and NotoSansArabic all draw the letter A as .notdef — so
    "進撃の巨人 (2013)" came out with the year as tofu boxes.
    """

    def test_pure_latin_is_one_run(self):
        # The common case, and the one that must keep taking the old path:
        # one run means one draw call with the font the caller resolved.
        self.assertEqual(pilfont.runs("Blade Runner 2049"),
                         [("latin", "Blade Runner 2049")])

    def test_a_mixed_title_splits_at_the_script_boundary(self):
        self.assertEqual(pilfont.runs("進撃の巨人 (2013)"),
                         [("cjk", "進撃の巨人 "), ("latin", "(2013)")])

    def test_whitespace_does_not_start_a_run(self):
        """A space is blank in every face, so splitting on it would double
        the run count of an ordinary sentence for no visible difference."""
        self.assertEqual(pilfont.runs("привет мир"),
                         [("latin", "привет мир")])
        self.assertEqual(len(pilfont.runs("東京 の 夜")), 1)

    def test_digits_are_latin_not_neutral(self):
        """The whole bug in one assertion. If digits rode along with the
        surrounding run they would be drawn with the CJK face, which is
        exactly where the tofu came from."""
        self.assertEqual(pilfont.runs("巨人2013"),
                         [("cjk", "巨人"), ("latin", "2013")])

    def test_alternating_scripts_keep_their_order(self):
        self.assertEqual(pilfont.runs("A東B"),
                         [("latin", "A"), ("cjk", "東"), ("latin", "B")])

    def test_empty(self):
        self.assertEqual(pilfont.runs(""), [])
        self.assertEqual(pilfont.runs(None), [])


class TestHebrew(unittest.TestCase):
    """Hebrew has a face of its own (F33).

    It was folded into "latin" on the strength of DejaVu having it. So does
    Arial. `NotoSans-Regular.ttf` -- third in the Latin chain -- does not,
    so on a host with Noto Sans and no DejaVu every Hebrew title was a row
    of boxes in every baked bitmap. Exactly #713's shape, in a line nobody
    had edited.
    """

    def test_the_hebrew_block_is_its_own_script(self):
        for cp in (0x05D0, 0x05EA, 0x0590, 0x05FF):
            self.assertEqual(pilfont.script_of_char(cp), "hebrew",
                             "U+%04X" % cp)

    def test_the_presentation_forms_go_with_it(self):
        """U+FB1D-FB4F is Hebrew too, and was landing in the `cp >= 0x2E80`
        CJK catch-all -- measured: NotoSansCJK cannot draw it."""
        for cp in (0xFB1D, 0xFB2A, 0xFB4F):
            self.assertEqual(pilfont.script_of_char(cp), "hebrew",
                             "U+%04X" % cp)

    def test_the_latin_ligatures_next_door_are_left_alone(self):
        """U+FB00-FB1C is the Latin/Armenian half of the same block, and the
        CJK face it currently resolves to *can* draw it (measured). Moving
        it would be churn against nothing."""
        self.assertEqual(pilfont.script_of_char(0xFB01), "cjk")

    def test_arabic_presentation_forms_b_reaches_the_arabic_face(self):
        """U+FE70-FEFF: `has_rtl` already called it RTL while
        `script_of_char` sent it to CJK, so the whole line was drawn with a
        face that cannot draw a word of it."""
        for cp in (0xFE70, 0xFE8D, 0xFEFC):
            self.assertEqual(pilfont.script_of_char(cp), "arabic",
                             "U+%04X" % cp)

    def test_every_rtl_codepoint_maps_to_an_rtl_face(self):
        """The invariant behind all four tests above, and the one that
        catches the next range added to either table.

        `has_rtl` decides that a line is drawn with ONE face; `script_of`
        decides which. If a codepoint is RTL and its script is neither
        Hebrew nor Arabic, the one face chosen is by definition not a face
        for it -- which is how U+FE70-FEFF ended up on a CJK face.
        """
        for lo, hi in pilfont._RTL_RANGES:
            for cp in (lo, (lo + hi) // 2, hi):
                self.assertIn(pilfont.script_of_char(cp),
                              ("hebrew", "arabic"),
                              "U+%04X is RTL but maps to %r"
                              % (cp, pilfont.script_of_char(cp)))

    def test_the_hebrew_face_carries_the_punctuation_around_it(self):
        """An RTL face has to cover the whole LINE, not just the script.

        `has_rtl` gives an RTL line to one face because Pillow reorders
        bidi within a draw call and cannot across several -- so unlike
        every other script here, there is no Latin run for the full stop
        and the year to fall back to. `NotoSansHebrew-Regular.ttf` is 145
        codepoints and has no ASCII at all, so ordering it first drew every
        Hebrew sentence with its stop as a box.
        """
        from PIL import Image, ImageDraw

        face = pilfont.font("hebrew", 28)

        def bitmap(text):
            img = Image.new("L", (200, 48), 0)
            ImageDraw.Draw(img).text((2, 2), text, font=face, fill=255)
            return img.tobytes()

        tofu = bitmap("\U000FFFFF")
        if bitmap("א") == tofu:
            self.skipTest("no Hebrew-carrying face installed on this host")
        for ch in (".", ",", "0", "9", "(", ")"):
            self.assertNotEqual(bitmap(ch), tofu,
                                "the Hebrew face draws %r as tofu, and an "
                                "RTL line has no other face to use" % ch)

    def test_the_noto_only_host_f33_was_about_still_gets_hebrew(self):
        """F33's own case, under the order F35 reversed.

        F33 existed for the host with Noto Sans and no DejaVu. Putting
        DejaVu first for the punctuation moved Noto to *last*, so the
        property F33 was about is now the one an order change could quietly
        drop — and testing the new first choice does not test it.

        The fixture is the whole chain cut down to what that host has, and
        it took three attempts to make it fail for its name: removing
        DejaVu from the Hebrew list alone leaves DejaVu drawing the Hebrew
        through the Latin chain `font()` appends to every script, and
        removing it from both still leaves `arial.ttf`, which is installed
        here and has Hebrew. Both versions passed with the Noto entries
        deleted outright.
        """
        from PIL import Image, ImageDraw, ImageFont

        backstop = None
        for name in ("NotoSans-Regular.ttf",
                     "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf"):
            try:
                ImageFont.truetype(name, 28)
            except OSError:
                continue
            backstop = name
            break
        if backstop is None:
            self.skipTest("no Noto Sans here to stand in for that host")

        for script in ("hebrew", "latin"):
            saved = list(pilfont._CANDIDATES[script])
            self.addCleanup(pilfont._CANDIDATES.__setitem__, script, saved)
        self.addCleanup(pilfont.clear_cache)
        pilfont._CANDIDATES["hebrew"] = [
            name for name in pilfont._CANDIDATES["hebrew"] if "Noto" in name]
        # Measured in F33: the Latin Noto has no Hebrew at all, which is
        # what made that host's titles boxes and is what makes it the right
        # backstop here — if the Hebrew entries go, this is what draws.
        pilfont._CANDIDATES["latin"] = [backstop]
        pilfont.clear_cache()

        face = pilfont.font("hebrew", 28)

        def bitmap(text):
            img = Image.new("L", (120, 48), 0)
            ImageDraw.Draw(img).text((2, 2), text, font=face, fill=255)
            return img.tobytes()

        # No "can this face draw at all" probe: a Latin character against
        # the Hebrew-only face IS tofu -- that is F35 -- and using one as
        # the guard made this skip on the real code and fail on the
        # mutation, which is the wrong way round in both directions.
        self.assertNotEqual(
            bitmap("שלום"), bitmap("\U000FFFFF" * 4),
            "the Noto-only host is back to a row of boxes, which is F33")

    def test_a_hebrew_title_reaches_a_face_that_has_it(self):
        """Against a Latin face measured to lack Hebrew -- which is what a
        box with Noto Sans and no DejaVu resolves."""
        from PIL import Image, ImageDraw, ImageFont

        def bitmap(font, text="א"):
            img = Image.new("L", (60, 48), 0)
            ImageDraw.Draw(img).text((2, 2), text, font=font, fill=255)
            return img.tobytes()

        saved = dict(pilfont._CANDIDATES)
        self.addCleanup(pilfont.clear_cache)
        self.addCleanup(pilfont._CANDIDATES.update, saved)
        self.addCleanup(pilfont._CANDIDATES.clear)

        hebrewless = None
        for name in ("NotoSans-Regular.ttf",
                     "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf"):
            try:
                face = ImageFont.truetype(name, 28)
            except OSError:
                continue
            if bitmap(face) == bitmap(face, "\U000FFFFF"):
                hebrewless = name
                break
        if hebrewless is None:
            self.skipTest("no Latin face measured to lack Hebrew here")

        pilfont._CANDIDATES["latin"] = [hebrewless]
        pilfont.clear_cache()
        hebrew = pilfont.font_for("סרט", 28)
        self.assertNotEqual(bitmap(hebrew), bitmap(hebrew, "\U000FFFFF"),
                            "a Hebrew title still resolves a face without it")


class TestRtl(unittest.TestCase):
    """Right-to-left strings are deliberately left on one face.

    Pillow reorders bidi text within a single draw call and cannot across
    several, so drawing runs left to right in logical order would put the
    Arabic in the wrong place. Tofu in one run is an ugly line; reordered
    text is a wrong one.
    """

    def test_arabic_and_hebrew_are_flagged(self):
        self.assertTrue(pilfont.has_rtl("الفيلم (2013)"))
        self.assertTrue(pilfont.has_rtl("סרט"))

    def test_everything_else_is_not(self):
        for text in ("Blade Runner", "進撃の巨人 (2013)", "ภาพยนตร์", ""):
            self.assertFalse(pilfont.has_rtl(text), text)


class TestDrawAndMeasure(unittest.TestCase):
    """Drawing and measuring have to split identically.

    They disagree by a lot when they disagree at all: a face that cannot draw
    a run renders it as .notdef boxes, which are *wider* than the digits they
    stand in for (measured: 248px against 189px for one caption), so
    measuring one way and drawing the other ellipsizes a caption that fitted.
    """

    def setUp(self):
        from PIL import Image, ImageDraw
        self.img = Image.new("L", (400, 40), 0)
        self.draw = ImageDraw.Draw(self.img)

    def measure(self, text, font):
        return pilfont.text_length(self.draw, text, font)

    def test_length_matches_pil_for_a_single_run(self):
        font = pilfont.font_for("Blade Runner", 20)
        self.assertEqual(self.measure("Blade Runner", font),
                         self.draw.textlength("Blade Runner", font=font))

    def test_a_mixed_string_measures_as_the_sum_of_its_runs(self):
        font = pilfont.font_for("進撃の巨人 (2013)", 20)
        parts = pilfont.runs("進撃の巨人 (2013)")
        expected = sum(
            self.draw.textlength(chunk,
                                 font=pilfont.font(script, 20, False))
            for script, chunk in parts)
        self.assertAlmostEqual(self.measure("進撃の巨人 (2013)", font),
                               expected, places=3)

    def test_a_mixed_string_is_drawn_run_by_run_on_one_baseline(self):
        """What draw_text promises, asserted against the drawing it claims
        to be equivalent to: each run with its own face, all of them sharing
        the tallest ascent in the line.

        The shared baseline is not a detail. PIL's default vertical anchor is
        the *ascender*, and two faces do not share one, so anchoring each run
        that way staggers them by the difference -- which on a CJK face
        against DejaVu is several pixels of visible step mid-caption.
        """
        from PIL import Image, ImageDraw

        text = "進撃の巨人 (2013)"
        font = pilfont.font_for(text, 20)
        parts = pilfont.runs(text)
        if len(parts) < 2:
            self.skipTest("this host resolves the whole string to one face")
        faces = [pilfont.font(script, 20, False) for script, _c in parts]
        if len({id(f) for f in faces}) == 1:
            self.skipTest("no separate CJK face installed on this host")

        got = Image.new("L", (400, 40), 0)
        pilfont.draw_text(ImageDraw.Draw(got), (3, 5), text, font, fill=255)

        want = Image.new("L", (400, 40), 0)
        drawer = ImageDraw.Draw(want)
        baseline = 5 + max(f.getmetrics()[0] for f in faces)
        x = 3.0
        for (_script, chunk), face in zip(parts, faces):
            drawer.text((x, baseline), chunk, font=face, fill=255,
                        anchor="ls")
            x += drawer.textlength(chunk, font=face)
        self.assertEqual(got.tobytes(), want.tobytes())

    def test_the_latin_run_is_not_what_the_cjk_face_would_have_drawn(self):
        """A guard on the premise. If the host's CJK face happens to cover
        Latin, everything above passes with the fix reverted -- so say so
        rather than reporting a pass that proves nothing."""
        from PIL import Image, ImageDraw

        text = "進撃の巨人 (2013)"
        cjk = pilfont.font_for(text, 20)
        latin = pilfont.font("latin", 20)
        if cjk is latin:
            self.skipTest("no separate CJK face installed on this host")

        def bitmap(font):
            img = Image.new("L", (200, 40), 0)
            ImageDraw.Draw(img).text((2, 4), "(2013)", font=font, fill=255)
            return img.tobytes()

        if bitmap(cjk) == bitmap(latin):
            self.skipTest("this host's CJK face draws Latin identically")
        self.assertNotEqual(
            bitmap(cjk), bitmap(latin),
            "the two faces draw Latin the same, so this file cannot tell a "
            "fixed render from a broken one")

    def test_a_single_run_string_is_drawn_exactly_as_before(self):
        """The safety property: only strings that were broken change."""
        from PIL import Image, ImageDraw

        text, font = "Blade Runner 2049", pilfont.font("latin", 20)
        old = Image.new("L", (400, 40), 0)
        ImageDraw.Draw(old).text((3, 5), text, font=font, fill=255)
        new = Image.new("L", (400, 40), 0)
        pilfont.draw_text(ImageDraw.Draw(new), (3, 5), text, font, fill=255)
        self.assertEqual(old.tobytes(), new.tobytes())


class TestSymbolRuns(unittest.TestCase):
    """#713 — the rating star drew as a tofu box on Windows.

    Pillow has no fallback and the Latin face it lands on there is Arial,
    which has no U+2605 (nor U+2713, U+25B6; measured against segoeui,
    tahoma, verdana and calibri too, none of which has it either). So the
    symbol blocks get a face of their own.
    """

    def test_a_star_is_a_symbol_run_not_a_latin_one(self):
        self.assertEqual(pilfont.runs("★ 8.1"),
                         [("symbol", "★ "), ("latin", "8.1")])

    def test_the_meta_line_splits_around_the_rating(self):
        """The string the bug was reported against: components.detail
        builds "year · runtime · rating · genres" and the banner bakes it."""
        self.assertEqual(
            pilfont.runs("1998   ·   R   ·   ★ 8.1   ·   Drama"),
            [("latin", "1998   ·   R   ·   "),
             ("symbol", "★ "),
             ("latin", "8.1   ·   Drama")])

    def test_ordinary_typography_is_not_sent_to_the_symbol_face(self):
        """The cost of over-claiming. Dashes, ellipses, middots, currency,
        maths and letterlike marks are in every Latin face; classifying them
        as symbols would split almost every caption the app draws."""
        for text in ("Fahrenheit 451 — the sequel", "WALL·E", "Naïve…",
                     "Alien³", "™ Studios", "a ≥ b", "€10", "«Léon»"):
            self.assertEqual(pilfont.runs(text), [("latin", text)], text)

    def test_a_symbol_never_hijacks_a_cjk_string(self):
        self.assertEqual(pilfont.runs("★ 進撃"),
                         [("symbol", "★ "), ("cjk", "進撃")])

    def test_a_symbol_does_not_outrank_a_real_script(self):
        """`script_of` picks the ONE face an unsplittable string is drawn
        with, and for an RTL string that is every character of it -- Pillow
        reorders bidi within a single draw call and cannot across several,
        so `draw_text` refuses to split. A star appearing before the Arabic
        must not therefore choose the face: measured, Segoe UI Symbol (the
        Windows symbol face) has no Arabic and no Hebrew at all, so the
        whole genre would draw as boxes.
        """
        self.assertEqual(pilfont.script_of("1998 · ★ 8.1 · دراما"), "arabic")
        self.assertEqual(pilfont.script_of("★ 進撃"), "cjk")
        self.assertEqual(pilfont.script_of("★ ภาพยนตร์"), "thai")

    def test_the_stamp_is_what_lets_a_face_be_asked_what_it_is_for(self):
        """`_run_face`'s contract, in isolation. What it is *for* is
        asserted through `draw_text` in
        `test_a_wrapped_symbol_only_line_is_re_resolved_through_draw_text`,
        because a unit test of the helper cannot show that anything calls
        it."""
        latin = pilfont.font("latin", 28)
        self.assertEqual(getattr(latin, "_jms_script", None), "latin")
        self.assertIs(pilfont._run_face(latin, "symbol"),
                      pilfont.font("symbol", 28))
        self.assertIs(pilfont._run_face(latin, "latin"), latin)

    def test_an_unstamped_face_still_gets_a_real_face_per_run(self):
        """The symmetric direction of the rule below, and the one it must
        NOT be extended to.

        Leaving a hand-built font alone is right for a string that is one
        run: the caller asked for that face and the face can draw it. It is
        wrong for a MIXED string, which is the whole reason this path
        exists -- a Latin face cannot draw the CJK run, and answering "the
        font you passed" for every run puts the tofu back.
        """
        from PIL import Image, ImageDraw, ImageFont

        latin_path = pilfont._resolved.get(("latin", False))
        pilfont.font("latin", 20)                     # ensure it resolved
        latin_path = pilfont._resolved.get(("latin", False))
        if not latin_path:
            self.skipTest("no Latin face resolved on this host")
        home_made = ImageFont.truetype(latin_path, 20)
        self.assertIsNone(getattr(home_made, "_jms_script", None))

        text = "進撃 (2013)"
        cjk = pilfont.font("cjk", 20)
        if cjk is pilfont.font("latin", 20):
            self.skipTest("no separate CJK face installed on this host")

        img = Image.new("L", (300, 40), 0)
        pilfont.draw_text(ImageDraw.Draw(img), (3, 5), text, home_made,
                          fill=255)
        plain = Image.new("L", (300, 40), 0)
        ImageDraw.Draw(plain).text((3, 5), text, font=home_made, fill=255)
        self.assertNotEqual(
            img.tobytes(), plain.tobytes(),
            "every run was drawn with the caller's own face, so the CJK "
            "run is whatever that face does with characters it lacks")

    def test_an_unstamped_face_is_left_exactly_as_it_was_passed(self):
        """A caller who built a face by hand gets that face, whatever the
        run is: this is what keeps the single-run path byte-identical to
        what it drew before any of the script machinery existed."""
        from PIL import ImageFont

        home_made = ImageFont.load_default()
        self.assertIs(pilfont._run_face(home_made, "symbol"), home_made)

    def test_a_symbol_does_not_outrank_hebrew_either(self):
        """Hebrew was the case the "another script won" rule did not cover:
        it mapped to "latin", so nothing outranked the star, while the line
        was still RTL and still drawn with one face -- and Segoe UI Symbol
        has no Hebrew. F33 gave Hebrew a script of its own, so it is caught
        by the same early return as every other script now, rather than by
        the "are there words at all" half. The property is unchanged; the
        answer is a better face than it used to be."""
        self.assertTrue(pilfont.has_rtl("★ סרט"))
        self.assertEqual(pilfont.script_of("★ סרט"), "hebrew")

    def test_a_symbol_is_never_the_answer_for_a_string_with_words_in_it(self):
        """`script_of` picks the face for the *words*, and a symbol is not
        one. It is also the face a caller hands `draw_text` for a wrapped
        or ellipsized SUBSTRING, which the symbol need not have survived
        into -- see `test_a_line_ellipsized_before_the_star...`."""
        self.assertEqual(pilfont.script_of("1998 · ★ 8.1 · Drama"), "latin")
        self.assertEqual(pilfont.script_of("Drama"), "latin")
        # ...and the runs still send the star somewhere that has one.
        self.assertIn(("symbol", "★ "), pilfont.runs("★ 8.1"))

    def test_a_string_that_is_ONLY_symbols_does_answer_the_symbol_face(self):
        """There are no words to protect, and something has to draw it.

        This is not a nicety: `components.placeholder_glyph` answers with
        the first character of a title when no icon fits, and
        `strips._paint_poster` draws that glyph with a bare
        ``ImageDraw.text`` -- no runs, no `_run_face`, just the face
        `font_for` picked. An album called "★" gets a tofu box on Windows
        if this answers "latin", which is #713 again on a second path.
        """
        for text in ("★", "♪", "★ ★ ★", " ▶ "):
            self.assertEqual(pilfont.script_of(text), "symbol", text)

    def test_the_placeholder_glyph_path_resolves_a_face_that_has_it(self):
        """The call `strips._paint_poster` actually makes, end to end."""
        from jellyfin_mpv_shim.mpvtk_browser.components import (
            placeholder_glyph)

        glyph = placeholder_glyph({"Type": "Video", "Name": "★ Picks"})
        self.assertEqual(glyph, "★")
        self.assertEqual(pilfont.script_of(glyph), "symbol")


class TestSymbolFace(unittest.TestCase):
    """That the split actually reaches a face carrying the glyph.

    The bug is invisible on a host whose Latin face already has the star --
    which is every Linux box with DejaVu, i.e. every machine this suite
    normally runs on. So the Latin candidate list is pointed at a real face
    measured to lack U+2605, and the property is asserted against that.
    """

    #: Faces on this box that do not carry U+2605. Verified in the test
    #: rather than trusted: a font package changing under us must skip,
    #: not pass.
    STARLESS = ("/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf",
                "/usr/share/fonts/truetype/crosextra/Carlito-Regular.ttf",
                "C:\\Windows\\Fonts\\arial.ttf")

    def setUp(self):
        self._saved = dict(pilfont._CANDIDATES)
        pilfont.clear_cache()

    def tearDown(self):
        pilfont._CANDIDATES.clear()
        pilfont._CANDIDATES.update(self._saved)
        pilfont.clear_cache()

    def _bitmap(self, font, text="★"):
        from PIL import Image, ImageDraw

        img = Image.new("L", (60, 48), 0)
        ImageDraw.Draw(img).text((2, 2), text, font=font, fill=255)
        return img.tobytes()

    def _starless(self):
        import os

        from PIL import ImageFont

        for path in self.STARLESS:
            if not os.path.exists(path):
                continue
            font = ImageFont.truetype(path, 28)
            # .notdef against a codepoint nothing assigns: if the star draws
            # the same box, this face is the fixture we want.
            if self._bitmap(font) == self._bitmap(font, "\U000FFFFF"):
                return path
        return None

    def test_the_star_is_not_the_tofu_the_latin_face_would_have_drawn(self):
        starless = self._starless()
        if starless is None:
            self.skipTest("no face measured to lack U+2605 on this host")
        pilfont._CANDIDATES["latin"] = [starless]
        pilfont.clear_cache()
        symbol = pilfont.font("symbol", 28)
        latin = pilfont.font("latin", 28)
        if self._bitmap(symbol) == self._bitmap(symbol, "\U000FFFFF"):
            self.skipTest("no symbol-carrying face installed on this host")
        self.assertNotEqual(self._bitmap(symbol), self._bitmap(latin),
                            "the symbol run drew the Latin face's tofu")

    def test_draw_text_puts_the_star_on_the_symbol_face_AND_nothing_else(self):
        """End to end, through the call the banner actually makes.

        Asserted against an explicit run-by-run rendering rather than
        against "not what the Latin face would have drawn". That weaker
        form passes just as happily against drawing the WHOLE string in the
        symbol face -- which is a different bug (Segoe UI Symbol's digits
        are not Arial's, and it has no Arabic at all) that the weaker
        assertion cannot see. Same construction as the CJK case above.
        """
        from PIL import Image, ImageDraw

        starless = self._starless()
        if starless is None:
            self.skipTest("no face measured to lack U+2605 on this host")
        pilfont._CANDIDATES["latin"] = [starless]
        pilfont.clear_cache()
        symbol, latin = pilfont.font("symbol", 28), pilfont.font("latin", 28)
        if self._bitmap(symbol) == self._bitmap(symbol, "\U000FFFFF"):
            self.skipTest("no symbol-carrying face installed on this host")
        if symbol is latin:
            self.skipTest("this host resolves both to one face")

        text = "2001   ·   ★ 8.1"
        parts = pilfont.runs(text)
        self.assertEqual([script for script, _c in parts],
                         ["latin", "symbol", "latin"],
                         "the premise: this string has three runs")

        got = Image.new("L", (400, 48), 0)
        pilfont.draw_text(ImageDraw.Draw(got), (3, 5), text,
                          pilfont.font_for(text, 28), fill=255)

        want = Image.new("L", (400, 48), 0)
        drawer = ImageDraw.Draw(want)
        faces = [symbol if script == "symbol" else latin
                 for script, _c in parts]
        baseline = 5 + max(f.getmetrics()[0] for f in faces)
        x = 3.0
        for (_script, chunk), face in zip(parts, faces):
            drawer.text((x, baseline), chunk, font=face, fill=255,
                        anchor="ls")
            x += drawer.textlength(chunk, font=face)
        self.assertEqual(got.tobytes(), want.tobytes())

    def test_a_wrapped_symbol_only_line_is_re_resolved_through_draw_text(self):
        """`_run_face` asserted through the call that uses it, not directly.

        The reachable case now that `script_of` protects words: a caption
        whose face was chosen from "★ 8.1" (Latin) and which then wraps
        down to the star alone. One run, and it is not the font's script.
        """
        from PIL import Image, ImageDraw

        starless = self._starless()
        if starless is None:
            self.skipTest("no face measured to lack U+2605 on this host")
        pilfont._CANDIDATES["latin"] = [starless]
        pilfont.clear_cache()
        symbol, latin = pilfont.font("symbol", 28), pilfont.font("latin", 28)
        if symbol is latin:
            self.skipTest("this host resolves both to one face")

        # ...and that the symbol face actually has a star. With no symbol
        # candidate installed, `font("symbol")` falls back down the LATIN
        # list -- which this test has just pointed at a starless face -- so
        # `got` and `want` would agree on identical tofu and the assertion
        # would pass having tested nothing.
        if self._bitmap(symbol) == self._bitmap(symbol, "\U000FFFFF"):
            self.skipTest("no symbol-carrying face installed on this host")

        chosen = pilfont.font_for("★ 8.1", 28)          # -> the Latin face
        self.assertIs(chosen, latin, "the premise: a Latin-stamped font")

        got = Image.new("L", (120, 48), 0)
        pilfont.draw_text(ImageDraw.Draw(got), (3, 5), "★", chosen, fill=255)
        want = Image.new("L", (120, 48), 0)
        ImageDraw.Draw(want).text((3, 5), "★", font=symbol, fill=255)
        self.assertEqual(got.tobytes(), want.tobytes(),
                         "the star kept the Latin face it was handed")
        # ...and measuring agrees with it, or a caption ellipsizes against
        # a width it is not drawn at.
        d = ImageDraw.Draw(Image.new("L", (10, 10)))
        self.assertEqual(pilfont.text_length(d, "★", chosen),
                         d.textlength("★", font=symbol))

    def test_a_wrapped_rtl_line_is_re_resolved_too(self):
        """The symmetric direction of the wrapped-substring repair.

        `has_rtl` makes `draw_text` take a single draw call with the face it
        was handed -- necessary, because Pillow reorders bidi within a call
        and cannot across several. But "the face it was handed" was chosen
        for a longer string, so an Arabic-only line can arrive holding a CJK
        face. One draw call is still one draw call with the *right* face, so
        the bypass must re-resolve rather than skip.

        **The premise is now stated rather than produced.** It used to be
        `font_for("東京 دراما")`, asserted to come back CJK-stamped -- and
        that was the misclassification `TestMixedRtlLine` now forbids: RTL
        outranks an earlier script precisely because a CJK face draws Arabic
        as unjoined boxes in logical order. The fixture was the bug. Handing
        the CJK face in directly tests the same bypass and no longer depends
        on a caller being wrong first.
        """
        from PIL import Image, ImageDraw

        cjk, arabic = pilfont.font("cjk", 28), pilfont.font("arabic", 28)
        latin = pilfont.font("latin", 28)
        if cjk is latin or arabic is latin or cjk is arabic:
            self.skipTest("this host has no separate CJK and Arabic faces")

        chosen = cjk
        self.assertEqual(getattr(chosen, "_jms_script", None), "cjk",
                         "the premise: a CJK-stamped font")

        line = "دراما"
        got = Image.new("L", (200, 48), 0)
        pilfont.draw_text(ImageDraw.Draw(got), (3, 5), line, chosen, fill=255)
        want = Image.new("L", (200, 48), 0)
        ImageDraw.Draw(want).text((3, 5), line, font=arabic, fill=255)
        self.assertEqual(got.tobytes(), want.tobytes(),
                         "the Arabic line kept the CJK face")
        d = ImageDraw.Draw(Image.new("L", (10, 10)))
        self.assertEqual(pilfont.text_length(d, line, chosen),
                         d.textlength(line, font=arabic))

    def test_a_line_ellipsized_before_the_star_is_still_drawn_in_Latin(self):
        """The face is chosen from the WHOLE string and then a *substring*
        is drawn with it.

        `components/banner.py` picks `pil_font(text=meta)` for the whole
        meta line, wraps/ellipsizes it to the width, and draws the result;
        `cast.py` picks one face for a synopsis and draws it line by line;
        `strips.py` does the same for a caption. So a line the star did not
        survive into is handed the star's face -- and Segoe UI Symbol's
        Latin is not Arial's, which turns one rating into a different
        typeface for a whole paragraph.
        """
        from PIL import Image, ImageDraw

        starless = self._starless()
        if starless is None:
            self.skipTest("no face measured to lack U+2605 on this host")
        pilfont._CANDIDATES["latin"] = [starless]
        pilfont.clear_cache()
        symbol, latin = pilfont.font("symbol", 28), pilfont.font("latin", 28)
        if symbol is latin:
            self.skipTest("this host resolves both to one face")

        full = "2001   ·   PG-13   ·   ★ 8.1   ·   Drama"
        line = "2001   ·   PG-13   ·   …"      # what wrap_pil hands back
        font = pilfont.font_for(full, 28)      # chosen from the FULL string

        got = Image.new("L", (400, 48), 0)
        pilfont.draw_text(ImageDraw.Draw(got), (3, 5), line, font, fill=255)
        want = Image.new("L", (400, 48), 0)
        ImageDraw.Draw(want).text((3, 5), line, font=latin, fill=255)
        self.assertEqual(got.tobytes(), want.tobytes(),
                         "a Latin-only line was drawn in the symbol face")

    def test_the_latin_runs_are_not_drawn_by_the_symbol_face(self):
        """A guard on the premise of the test above: if the symbol face
        happened to draw digits identically to the Latin one, that
        assertion would pass against a whole-string symbol render too."""
        starless = self._starless()
        if starless is None:
            self.skipTest("no face measured to lack U+2605 on this host")
        pilfont._CANDIDATES["latin"] = [starless]
        pilfont.clear_cache()
        symbol, latin = pilfont.font("symbol", 28), pilfont.font("latin", 28)
        if symbol is latin:
            self.skipTest("this host resolves both to one face")
        if self._bitmap(symbol, "2001") == self._bitmap(latin, "2001"):
            self.skipTest("the two faces draw digits identically here")
        self.assertNotEqual(self._bitmap(symbol, "2001"),
                            self._bitmap(latin, "2001"))


class TestCjkCoverage(unittest.TestCase):
    """#736: a Simplified Chinese library drawn with a Japanese face.

    The whole class asserts a *drawn glyph is not the face's own tofu*.
    Every other CJK test in this file asserts a script name or that
    something non-None came back, which is why none of them could fail
    while the resolved face could not draw the string.

    Measured 2026-09-08, and it is what makes ordering the list unfixable:
    no single face on a stock Windows 10 covers all four CJK languages.
    `msgothic.ttc` (what `_load` picks there today) has zh-Hant and ja and
    misses 4 of the 8 codepoints in #736's own title; `simsun.ttc` and
    `msyh.ttc` have the Chinese and no Hangul; `malgun.ttf` has the Hangul
    and misses most Han. On Linux the same split is IPAGothic / VL Gothic /
    Takao (ja, no zh-Hans) against NotoSansCJK (all four).
    """

    #: The title from the issue. Its two halves are the whole point: a
    #: Japanese face draws 花第一季 and tofus 莲电视剧, which is the partial
    #: garbling in the screenshot rather than a uniform row of boxes.
    TITLE = "莲花 电视剧 第一季"

    #: Faces measured to cover Japanese and *not* Simplified Chinese, in
    #: the order they are worth trying. Not candidate-list entries -- they
    #: are the fixture, standing in for the host in the issue.
    JA_ONLY = ("/usr/share/fonts/truetype/fonts-japanese-gothic.ttf",
               "/usr/share/fonts/truetype/vlgothic/VL-Gothic-Regular.ttf",
               "/usr/share/fonts/truetype/takao-gothic/TakaoGothic.ttf",
               "msgothic.ttc", "YuGothM.ttc", "YuGothR.ttc")

    def _bitmap(self, font, text):
        from PIL import Image, ImageDraw

        img = Image.new("L", (80, 60), 0)
        ImageDraw.Draw(img).text((2, 2), text, font=font, fill=255)
        return img.tobytes()

    def _tofu(self, font):
        return self._bitmap(font, "\U000FFFFF")

    def _missing(self, font, text):
        tofu = self._tofu(font)
        return [ch for ch in text if not ch.isspace()
                and self._bitmap(font, ch) == tofu]

    def _pin(self, names):
        """Cut the cjk list down to ``names`` for one test."""
        saved = list(pilfont._CANDIDATES["cjk"])
        savedb = list(pilfont._BOLD["cjk"])
        self.addCleanup(pilfont._CANDIDATES.__setitem__, "cjk", saved)
        self.addCleanup(pilfont._BOLD.__setitem__, "cjk", savedb)
        self.addCleanup(pilfont.clear_cache)
        pilfont._CANDIDATES["cjk"] = list(names)
        # A bold request would otherwise reach NotoSansCJK-Bold and answer
        # correctly for a reason this test is not about.
        pilfont._BOLD["cjk"] = []
        pilfont.clear_cache()

    def _fixture(self, needs=None):
        """``(ja_only_name, full_name)`` -- a face that reproduces the
        issue, and one that does not. Skips only where the host has no such
        pair at all, which no box this runs on is."""
        from PIL import ImageFont

        def opens(name):
            try:
                return ImageFont.truetype(name, 24)
            except (OSError, IOError):
                return None

        ja_only = None
        for name in self.JA_ONLY:
            face = opens(name)
            if face is None:
                continue
            if self._missing(face, self.TITLE):
                ja_only = name
                break
        full = None
        for name in pilfont._CANDIDATES["cjk"]:
            face = opens(name)
            if face is None:
                continue
            if not self._missing(face, (needs or "") + self.TITLE):
                full = name
                break
        if ja_only is None or full is None:
            self.skipTest("no face pair on this host reproduces #736 "
                          "(ja_only=%r, full=%r)" % (ja_only, full))
        return ja_only, full

    def test_a_simplified_chinese_title_is_not_drawn_by_a_japanese_face(self):
        """#736 itself, through the face `strips._font`/`imageutil.pil_font`
        hand to a baked caption."""
        ja_only, full = self._fixture()
        self._pin([ja_only, full])

        font = pilfont.font_for(self.TITLE, 24)
        self.assertEqual(
            [], self._missing(font, self.TITLE),
            "the caption face draws part of #736's title as tofu; it "
            "resolved the first name that OPENS, not the first that WORKS")

    def test_the_drawing_path_resolves_a_covering_face_too(self):
        """`draw_text` re-resolves per run, so it is a second resolver and
        not the one above -- and it is the one a tile caption goes through
        (`strips.py:1344`)."""
        from PIL import Image, ImageDraw

        ja_only, full = self._fixture()
        self._pin([ja_only, full])
        font = pilfont.font_for(self.TITLE, 24)

        def drawn(text):
            img = Image.new("L", (80, 60), 0)
            pilfont.draw_text(ImageDraw.Draw(img), (2, 2), text, font,
                              fill=255)
            return img.tobytes()

        tofu = drawn("\U000FFFFF")
        bad = [ch for ch in self.TITLE
               if not ch.isspace() and drawn(ch) == tofu]
        self.assertEqual([], bad,
                         "draw_text drew %r as tofu" % "".join(bad))

    def test_a_japanese_title_first_does_not_lock_the_face_for_a_chinese_one(
            self):
        """The step that a fix inside `_load` alone would not take.

        `_cache` is keyed ``(script, size, bold)`` with no text in it, so
        whichever title is drawn *first* in a session decides the face for
        every later one. A mixed library resolves ja, caches the ja-only
        face, and the Chinese titles below it are #736 again -- and the
        session order is not something a one-shot test can see.
        """
        ja_only, full = self._fixture(needs="進撃の巨人")
        self._pin([ja_only, full])

        for step, title in enumerate(("進撃の巨人", self.TITLE,
                                      "オリジナル", self.TITLE)):
            font = pilfont.font_for(title, 24)
            self.assertEqual(
                [], self._missing(font, title),
                "step %d (%r) drew tofu: the face cached for an earlier "
                "title is still being handed to a later one" % (step, title))

    def test_a_korean_title_is_not_drawn_by_a_chinese_face(self):
        """The sibling the issue did not mention.

        Hangul and Han share the one ``"cjk"`` bucket
        (`pilfont.py:script_of_char`), and the faces that carry Chinese
        mostly have no Hangul at all -- measured on `simsun.ttc`,
        `msyh.ttc`, `msjh.ttc` and `DroidSansFallbackFull.ttf`. So
        reordering the list for #736 moves the breakage rather than
        removing it.
        """
        from PIL import ImageFont

        korean = "오징어 게임"
        han_only = full = None
        for name in ("/usr/share/fonts/truetype/droid/"
                     "DroidSansFallbackFull.ttf", "simsun.ttc", "msyh.ttc",
                     "msjh.ttc") + tuple(pilfont._CANDIDATES["cjk"]):
            try:
                face = ImageFont.truetype(name, 24)
            except (OSError, IOError):
                continue
            miss = self._missing(face, korean)
            if miss and not self._missing(face, self.TITLE):
                han_only = han_only or name
            elif not miss:
                full = full or name
        if han_only is None or full is None:
            self.skipTest("no Han-without-Hangul face pair on this host")
        self._pin([han_only, full])

        font = pilfont.font_for(korean, 24)
        self.assertEqual([], self._missing(font, korean),
                         "a Korean title resolved a Han-only face")

    def test_the_arabic_face_is_still_chosen_for_a_pure_arabic_line(self):
        """Negative control for the deliberate decision at `pilfont.py:57`,
        **narrowed on purpose** once that decision was revisited.

        `NotoSansArabic-Regular.ttf` has the Arabic and **no A-Z**
        (measured), and the list keeps it first knowingly. The coverage
        check must not overturn that by asking the whole *line* to be
        covered as a matter of course -- so the script-only question is
        what a run asks, and this pins it.

        It used to assert the same thing for a line *with* ASCII in it, and
        that half was retired deliberately, not because it was
        inconvenient: `TestAnRtlLineCarriesWhatIsInIt` now prefers a face
        that carries the whole line **for RTL lines only**, because such a
        line gets one draw call and has no second run to fall back to. The
        trade 12.1 refused was global -- one Arabic face for every line -
        and this one is per line, so a pure Arabic title still keeps Noto's
        737/773 presentation forms. That is the assertion left here.
        """
        from PIL import ImageFont

        try:
            first = pilfont._CANDIDATES["arabic"][0]
            face = ImageFont.truetype(first, 24)
        except (OSError, IOError):
            self.skipTest("the first Arabic candidate is not installed here")
        if not self._missing(face, "S1"):
            self.skipTest("%s covers ASCII here, so there is nothing to "
                          "control for" % first)

        self.addCleanup(pilfont.clear_cache)
        pilfont.clear_cache()
        got = pilfont.font_for("مسلسل الحلقة", 24)
        self.assertEqual(
            [], self._missing(got, "مسلسل"),
            "the Arabic line lost its Arabic face")
        self.assertEqual(
            getattr(got, "path", None), getattr(face, "path", None),
            "a pure Arabic line was moved off %s, which is the face "
            "pilfont.py:57-62 keeps first on purpose" % first)

    def test_the_notdef_probes_agree_on_every_installed_candidate(self):
        """What the coverage check rests on, asserted against whatever
        faces this host actually has.

        Two halves, and the second is the one that took a correction.
        Three noncharacter codepoints must render the *same* thing as each
        other, or "differs from notdef" names no single reference. And a
        codepoint the face demonstrably HAS must come back covered, which
        is the property the check is actually used for.

        What is deliberately **not** asserted is that notdef differs from a
        space. Measured 2026-09-08: `simsun.ttc` renders a blank notdef and
        `NotoColorEmoji.ttf` renders notdef and space *identically* (both
        empty at its 136px strike). That is harmless because the only
        glyphs that render blank are whitespace and the check skips it --
        but it is not the invariant, and asserting it fails on a stock
        Debian box.
        """
        from PIL import ImageFont

        probes = ("\U000FFFFF", "\U0010FFFF", "\U000FFFFE")
        checked = 0
        for script, names in pilfont._CANDIDATES.items():
            for name in names:
                for size in ([24] + list(pilfont._STRIKES)
                             if script == "emoji" else [24]):
                    try:
                        face = ImageFont.truetype(name, size)
                    except (OSError, IOError):
                        continue
                    break
                else:
                    continue
                masks = [face.getmask(p, mode="L") for p in probes]
                first = bytes(masks[0])
                for probe, mask in zip(probes[1:], masks[1:]):
                    self.assertEqual(
                        (masks[0].size, first), (mask.size, bytes(mask)),
                        "%s renders %r and %r differently, so neither is a "
                        "reliable notdef reference" % (name, probes[0], probe))
                # Positive control, per face: something it has must not
                # look like notdef. Drawn from the samples the face's own
                # script list exists for, so a face with a blank notdef is
                # still held to a real answer.
                has = SCRIPT_SAMPLE[script][0]
                mask = face.getmask(has, mode="L")
                if (mask.size, bytes(mask)) != (masks[0].size, first):
                    checked += 1
                    continue
                # Not every candidate carries its list's script -- the
                # Latin backstops on the CJK list are there for the tofu
                # case, and `NotoSansGurmukhi` on the `indic` list covers
                # Gurmukhi and none of the other nine (measured), so a
                # single per-BUCKET character cannot be the control for a
                # bucket several faces share. Only a face that covers
                # nothing at all is a broken probe.
                self.assertTrue(
                    any(bytes(face.getmask(ch, mode="L")) != first
                        for ch in PROBE_ALPHABET),
                    "%s renders every probe character exactly as it renders "
                    "notdef, so the check cannot answer for it" % name)
                checked += 1
        self.assertGreater(checked, 3,
                           "too few faces installed to be evidence")

class TestMixedRtlLine(unittest.TestCase):
    """An RTL line mixed with another script: which face carries it.

    `has_rtl` gives the whole line to ONE face because Pillow reorders bidi
    within a draw call and cannot across several. `script_of` decides which,
    and it used to answer with the *first* non-Latin script it saw -- so a
    title with Japanese before Arabic handed the line to a CJK face and the
    Arabic came out as boxes, unjoined and in logical order.

    The module already states which way this trade goes, at `_RTL_RANGES`:
    *"reordered text is a wrong line where tofu is only an ugly one."* So RTL
    outranks. The CJK becomes tofu instead, which is the ugly answer rather
    than the wrong one.
    """

    def _bitmap(self, font, text):
        from PIL import Image, ImageDraw

        img = Image.new("L", (110, 60), 0)
        ImageDraw.Draw(img).text((2, 2), text, font=font, fill=255)
        return img.tobytes()

    def _missing(self, font, text):
        tofu = self._bitmap(font, "\U000FFFFF")
        return [ch for ch in text if not ch.isspace()
                and self._bitmap(font, ch) == tofu]

    def test_rtl_outranks_an_earlier_script(self):
        self.assertEqual(pilfont.script_of("進撃の巨人 مسلسل"), "arabic")
        self.assertEqual(pilfont.script_of("進撃の巨人 שלום"), "hebrew")

    def test_the_line_is_drawn_by_a_face_that_has_the_rtl(self):
        line = "進撃の巨人 مسلسل"
        self.addCleanup(pilfont.clear_cache)
        pilfont.clear_cache()
        _pieces, whole = pilfont._split(
            line, pilfont.font_for(line, 24), None)
        self.assertIsNotNone(whole, "an RTL line must be drawn with one face")
        arabic = [ch for ch in line if pilfont.has_rtl(ch)]
        if not self._missing(pilfont.font("arabic", 24), "".join(arabic)):
            self.assertEqual(
                [], self._missing(whole, "".join(arabic)),
                "the Arabic in a CJK-then-Arabic line is still boxes")

    def test_an_rtl_only_line_is_unchanged(self):
        """Control: the ordinary case must answer exactly as before."""
        self.assertEqual(pilfont.script_of("مسلسل (2013)"), "arabic")
        self.assertEqual(pilfont.script_of("שלום עולם."), "hebrew")

    def test_a_line_with_no_rtl_still_follows_the_first_script(self):
        """Control: RTL outranking must not disturb anything else."""
        self.assertEqual(pilfont.script_of("進撃の巨人 (2013)"), "cjk")
        self.assertEqual(pilfont.script_of("進撃 ภาพยนตร์"), "cjk")
        self.assertEqual(pilfont.script_of("ภาพยนตร์ 進撃"), "thai")


class TestFallbackAcrossSymbolSets(unittest.TestCase):
    """A symbol the symbol faces do not have, drawn by the emoji chain.

    Measured 2026-09-08 on Debian: of the 1108 codepoints `_SYMBOL_RANGES`
    claims, **223 are drawn by no face in the symbol chain or the Latin one
    behind it, and the emoji chain draws 219 of them** -- `Symbola` is in that
    list and is a symbol face in every respect except the bucket it sits in.
    That is the only cross-script fallback edge the measurement supports; a
    `cjk` edge rescues 22 and every one of them is already in the 219, and the
    33 "orphaned" Latin codepoints are the C0/C1 controls, which must not be
    rescued by anything.
    """

    def _bitmap(self, font, text):
        from PIL import Image, ImageDraw

        img = Image.new("L", (60, 60), 0)
        ImageDraw.Draw(img).text((2, 2), text, font=font, fill=255)
        return img.tobytes()

    def _draws(self, font, ch):
        return self._bitmap(font, ch) != self._bitmap(font, "\U000FFFFF")

    def _orphan(self):
        """A symbol codepoint the symbol chain cannot draw and the emoji
        chain can, discovered rather than hardcoded."""
        from PIL import ImageFont

        def faces(script, sizes):
            out = []
            for name in pilfont._CANDIDATES[script]:
                for want in sizes:
                    try:
                        out.append(ImageFont.truetype(name, want))
                        break
                    except (OSError, IOError):
                        continue
            return out

        sym = faces("symbol", [24]) + faces("latin", [24])
        # At the asked size only: the symbol chain does not probe strikes, so
        # a colour (CBDT) face is unreachable from it by design (pilfont's
        # _FALLBACK_SCRIPTS). Kubuntu has NotoColorEmoji and no outline emoji
        # face, and discovery that opened strikes "found" U+26E9 there.
        emo = faces("emoji", [24])
        if not sym or not emo:
            self.skipTest("no symbol face, or no emoji face the symbol chain "
                          "can open, installed here")
        for lo, hi in pilfont._SYMBOL_RANGES:
            for cp in range(lo, hi + 1):
                ch = chr(cp)
                if pilfont.script_of_char(cp) != "symbol":
                    continue
                if any(self._draws(f, ch) for f in sym):
                    continue
                if any(self._draws(f, ch) for f in emo):
                    return ch
        self.skipTest("this host's symbol chain orphans nothing the emoji "
                      "chain has")

    def test_an_orphaned_symbol_reaches_the_emoji_chain(self):
        ch = self._orphan()
        self.addCleanup(pilfont.clear_cache)
        pilfont.clear_cache()
        got = pilfont.font("symbol", 24, text=ch)
        self.assertTrue(
            self._draws(got, ch),
            "U+%04X is drawn by no symbol face and by an emoji-chain face, "
            "and still came back as tofu from %s"
            % (ord(ch), getattr(got, "path", "?")))

    def test_the_713_star_and_tick_still_come_from_the_symbol_chain(self):
        """The control that matters: #713 was the rating star drawing as
        tofu, and the fix was the symbol bucket. No colour face draws U+2605
        or U+2713, so if the emoji edge ever outranked the symbol chain for
        these, that regression comes straight back.
        """
        from PIL import ImageFont

        self.addCleanup(pilfont.clear_cache)
        pilfont.clear_cache()
        for ch in ("★", "✓"):
            got = pilfont.font("symbol", 24, text=ch)
            self.assertTrue(self._draws(got, ch),
                            "%r is tofu again (#713)" % ch)
            first = None
            for name in pilfont._CANDIDATES["symbol"]:
                try:
                    face = ImageFont.truetype(name, 24)
                except (OSError, IOError):
                    continue
                if self._draws(face, ch):
                    first = name
                    break
            if first is not None:
                # Basenames: Pillow resolves a bare candidate name through
                # the platform font path, so `got.path` is absolute and the
                # candidate string may not be.
                import os

                self.assertEqual(
                    os.path.basename(str(getattr(got, "path", ""))),
                    os.path.basename(str(first)),
                    "%r was moved off the symbol chain's own first answer"
                    % ch)

class TestPerCharacterFallback(unittest.TestCase):
    """A character the run's own face lacks, drawn by a face that has it.

    #740: "机动战士Z高达Ⅱ：恋人们" drew the Roman numeral as a box on
    Windows once the Han around it was fixed. U+2161 is neither CJK nor a
    symbol to `script_of_char`, so it lands in a *Latin* run -- and the
    Latin face on Windows is Arial, which has **7 of the 64 Number Forms**
    while every CJK face on the same machine has all of them (measured on
    the Windows VM, 2026-09-09, with `_draws`).

    The class of it, measured the same day: of the 9,103 assigned
    codepoints below U+2E80 that `script_of_char` calls "latin", Arial
    draws 2,375 and DejaVu 4,669 -- and of the 6,728 Arial misses, a CJK
    face already installed draws 906. GUIDE 12.4's "the only orphaned Latin
    codepoints are the C0/C1 controls" was measured on Debian, where the
    Latin face is DejaVu.
    """

    #: The scan below costs a getmask per (codepoint, face); shared so the
    #: class pays it once rather than once per test.
    _found = {}

    def setUp(self):
        self.addCleanup(pilfont.clear_cache)
        pilfont.clear_cache()

    def _chain(self, script, size):
        # The app's own chain, fontconfig's tail included: `_CANDIDATES`
        # alone misses faces the peel can reach, so "nothing draws it" was
        # wrong on any host where fontconfig finds one more.
        out, index = [], 0
        while True:
            entry = pilfont._opened(script, size, False, index)
            if entry is None:
                return out
            out.append(entry[1])
            index += 1

    def _draws(self, face, ch):
        ref = face.getmask("\U000FFFFF", mode="L")
        got = face.getmask(ch, mode="L")
        return (got.size, bytes(got)) != (ref.size, bytes(ref))

    def _scan(self, size):
        """``(orphan, undrawable)`` for this host, discovered not hardcoded.

        The orphan is a printable character no Latin candidate draws and
        some other chain does -- U+2161 on Windows, and on Debian the
        Hangul Jamo and the enclosed alphanumerics, which are the same bug
        with a different face. The undrawable one is a character *nothing*
        installed draws, which is the case the peel must leave alone.
        """
        import unicodedata

        if size in self._found:
            return self._found[size]
        latin = self._chain("latin", size)
        rescue = self._chain("symbol", size) + self._chain("cjk", size)
        orphan = undrawable = None
        if latin and rescue:
            for lo, hi in ((0x1100, 0x11FF), (0x2000, 0x2E7F)):
                for cp in range(lo, hi + 1):
                    ch = chr(cp)
                    if (pilfont.script_of_char(cp) != "latin" or ch.isspace()
                            or unicodedata.category(ch)[0] == "C"):
                        continue
                    if any(self._draws(f, ch) for f in latin):
                        continue
                    if any(self._draws(f, ch) for f in rescue):
                        if orphan is None:
                            orphan = ch
                    elif undrawable is None:
                        undrawable = ch
                    if orphan is not None and undrawable is not None:
                        break
                if orphan is not None and undrawable is not None:
                    break
        self._found[size] = (orphan, undrawable)
        return self._found[size]

    def _orphan(self, size=24):
        ch = self._scan(size)[0]
        if ch is None:
            self.skipTest("every printable codepoint this host's Latin face "
                          "misses is missing from every other chain too")
        return ch

    def _image(self, size=24):
        from PIL import Image, ImageDraw

        img = Image.new("L", (size * 4, size * 3), 0)
        return img, ImageDraw.Draw(img)

    def _ink(self, font, text, size=24):
        """What `draw_text` puts on a plate."""
        img, draw = self._image(size)
        pilfont.draw_text(draw, (2, 2), text, font, fill=255)
        return img.tobytes()

    def _plain(self, font, text, size=24):
        """What one `draw.text` with that face puts there -- the tofu, for
        a character the face does not have.

        **Not `draw_text` of a codepoint that cannot exist**: the notdef
        probes are astral and `script_of_char` sends them to the CJK face,
        so that reference is a different face's box and the comparison
        passes whatever happens. Measured, and it cost a mutation run.
        """
        img, draw = self._image(size)
        draw.text((2, 2), text, font=font, fill=255)
        return img.tobytes()

    def test_an_orphan_is_drawn_by_a_face_that_has_it(self):
        """The bug itself: the run's face draws a box, and a face on this
        host draws the character."""
        ch = self._orphan()
        fnt = pilfont.font("latin", 24)
        drawn = self._ink(fnt, ch)
        self.assertNotEqual(
            drawn, self._plain(fnt, ch),
            "U+%04X came back as the Latin face's own tofu" % ord(ch))
        self.assertNotEqual(drawn, self._ink(fnt, ""),
                            "U+%04X drew nothing at all" % ord(ch))

    def test_only_the_orphan_moves(self):
        """The letters around it keep the face they had. A chain that
        covered the *run* would re-typeset the whole word, which is the
        trade this peel exists to avoid."""
        ch = self._orphan()
        fnt = pilfont.font("latin", 24)
        pieces, whole = pilfont._split("A" + ch + "B", fnt, None)
        self.assertIsNone(whole, "the string was drawn with one face")
        self.assertEqual([chunk for _script, chunk, _face in pieces],
                         ["A", ch, "B"])
        self.assertIs(pieces[0][2], fnt)
        self.assertIs(pieces[2][2], fnt)
        self.assertTrue(self._draws(pieces[1][2], ch))

    def test_a_control_character_is_never_rescued(self):
        """GUIDE 12.4's rule, and it is not theoretical:
        `NotoSansSymbols2` draws a *picture* for every C0/C1 control, so a
        peel that took the first face with a glyph would turn a stray
        U+0085 in a title into a visible one."""
        fnt = pilfont.font("latin", 24)
        for ch in ("\x7f", "\x85", "\u200b"):
            pieces, whole = pilfont._split("A" + ch + "B", fnt, None)
            self.assertIsNotNone(
                whole, "%r was peeled off the run's own face" % ch)

    def test_a_character_nothing_draws_stays_where_it_was(self):
        """No face on the host has it, so there is nothing to move it to
        and the answer is the tofu there always was -- not a crash, and not
        a second face in the middle of a word."""
        ch = self._scan(24)[1]
        if ch is None:
            self.skipTest("this host draws every printable codepoint tried")
        fnt = pilfont.font("latin", 24)
        pieces, whole = pilfont._split("A" + ch + "B", fnt, None)
        self.assertIsNotNone(whole)

    def test_a_combining_character_is_never_split_from_its_base(self):
        """Shaping does not cross a run boundary, and the peel is one.

        Measured on the Windows VM: Segoe UI Symbol has no U+FE0F, so the
        first version of this peeled the variation selector onto the emoji
        face and drew "☂️" as two pieces -- which is the split `_JOINERS`
        exists to prevent, arriving one level down. Asked of a face that
        draws nothing at all, so every character is an orphan on every
        host.
        """
        class _Blank:
            size = (1, 1)

            def __bytes__(self):
                return b"\x00"

        class _NoGlyphFace:
            size = 24
            path = "<test: draws nothing>"

            def getmask(self, text, mode="L"):
                return _Blank()

        # Named here rather than asked of `_attaches`, and the rescue is
        # offered **only** for the joining characters: a test that asks the
        # function under test what counts as joining agrees with it however
        # it is broken, and one where the base moves to the same face as
        # its mark cannot see the split either. Both versions of this
        # passed with `_attaches` stubbed to False before it was built this
        # way.
        joins = {0xFE0F, 0xFE0E, 0x200D, 0x20E3, 0x0301}
        moved = _NoGlyphFace()

        def only_joiners(ch, script, size, bold, prefer=()):
            return moved if ord(ch) in joins else None

        real = pilfont._orphan_face
        self.addCleanup(setattr, pilfont, "_orphan_face", real)
        pilfont._orphan_face = only_joiners

        face = _NoGlyphFace()
        text = "1\ufe0f\u20e3 A\u0301 \u2602\ufe0f"
        pieces = pilfont._peel(text, face, "latin", ())
        self.assertTrue(pieces)
        for chunk, used in pieces:
            self.assertNotIn(
                ord(chunk[0]), joins,
                "a piece starts with U+%04X, which joins what is before it"
                % ord(chunk[0]))
            self.assertIs(used, face,
                          "%r was moved to a face offered only to the "
                          "characters that join" % chunk)

    def test_measuring_and_drawing_agree_after_a_peel(self):
        """Both go through `_split`, and a caption ellipsized against a
        width it is not drawn at is the failure this pins."""
        from PIL import Image, ImageDraw

        ch = self._orphan()
        draw = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
        for text in ("A" + ch + "B", ch, ch + ch, "A " + ch):
            fnt = pilfont.font_for(text, 24)
            self.assertAlmostEqual(pilfont.text_length(draw, text, fnt),
                                   pilfont.length(text, fnt), places=3,
                                   msg=repr(text))

    def test_the_740_title_has_no_tofu_left_in_it(self):
        """The issue's own string, drawn the way the browser draws it."""
        title = "机动战士Z高达Ⅱ：恋人们"
        size = 24
        installed = (self._chain("latin", size) + self._chain("cjk", size)
                     + self._chain("symbol", size))
        if not installed:
            self.skipTest("no fonts at all on this host")
        fnt = pilfont.font_for(title, size)
        pieces, whole = pilfont._split(title, fnt, None)
        if whole is not None:
            pieces = [(None, title, whole)]
        for _script, chunk, face in pieces:
            for ch in chunk:
                if not any(self._draws(f, ch) for f in installed):
                    continue        # nothing here can draw it; not our bug
                self.assertTrue(
                    self._draws(face, ch),
                    "U+%04X drew as tofu from %s"
                    % (ord(ch), getattr(face, "path", "?")))


class TestTheHostsOwnInventory(unittest.TestCase):
    """If this machine HAS a face for a script, the shim must find it.

    Every other test here asks whether the candidate lists behave correctly.
    This one asks whether they are *complete*, by looking at what is actually
    installed rather than at what the file claims -- which is the only way a
    missing entry can be caught, and it is the gap Codex named: there is an
    owner for `pilfont.py` and none for "the shipped artifact, with its real
    font inventory, renders a multilingual corpus".

    It found `mangal.ttf` -- the sole Windows entry for Devanagari -- to be
    **absent from Windows 10**, where Mangal became an optional feature, while
    `Nirmala.ttf` ships by default and covers the script completely. Hindi drew
    as boxes with Arial and nothing in the suite could tell, because every
    Devanagari assertion was about `script_of`.

    Deliberately host-driven and answer-free: it hardcodes no font name, so it
    reports what *this* machine can do and cannot go stale into a lie.
    """

    #: Script -> a string that script must be able to draw. Short, because
    #: each codepoint is a render on every face until one covers them all.
    #: Every bucket, so a script added without a face on a host that HAS
    #: one fails here rather than in a bug report. Straight from
    #: `SCRIPT_SAMPLE`, minus emoji -- `script_of` never answers "emoji"
    #: (a colour face's metrics would be wrong for a whole line), so
    #: `font_for` is the wrong question for it.
    SAMPLES = {script: text for script, (_ch, text)
               in SCRIPT_SAMPLE.items() if script != "emoji"}

    #: Where a system keeps fonts. A missing directory is skipped, so this
    #: costs nothing on a platform it does not describe.
    FONT_DIRS = (
        "/usr/share/fonts", "/usr/local/share/fonts",
        os.path.expanduser("~/.fonts"),
        os.path.expanduser("~/.local/share/fonts"),
        # Flatpak: the runtime's own /usr/share/fonts is a 95-file set with
        # no CJK, Thai or Indic face in it, and the HOST's fonts are
        # bind-mounted here instead. Pillow does not use fontconfig, so
        # these are exactly the directories it cannot see -- which is why
        # they belong in a test about what this host can do.
        "/run/host/fonts", "/run/host/local-fonts", "/run/host/user-fonts",
        r"C:\Windows\Fonts",
        os.path.join(os.environ.get("LOCALAPPDATA", ""),
                     "Microsoft", "Windows", "Fonts"),
        "/System/Library/Fonts", "/Library/Fonts",
        "/System/Library/Fonts/Supplemental",
    )

    @classmethod
    def _installed(cls):
        if getattr(cls, "_cache", None) is not None:
            return cls._cache
        found = []
        for directory in cls.FONT_DIRS:
            if not directory or not os.path.isdir(directory):
                continue
            for root, _dirs, files in os.walk(directory):
                for name in files:
                    if name.lower().endswith((".ttf", ".otf", ".ttc", ".otc")):
                        found.append(os.path.join(root, name))
        cls._cache = found
        return found

    def _covers(self, face, text):
        ref = face.getmask("\U000FFFFF", mode="L")
        for ch in text:
            mask = face.getmask(ch, mode="L")
            if (mask.size, bytes(mask)) == (ref.size, bytes(ref)):
                return False
        return True

    def test_every_script_this_host_can_draw_is_drawn(self):
        from PIL import ImageFont

        installed = self._installed()
        if len(installed) < 5:
            self.skipTest("no system font directory found here")

        self.addCleanup(pilfont.clear_cache)
        gaps = []
        for script, sample in sorted(self.SAMPLES.items()):
            pilfont.clear_cache()
            chosen = pilfont.font_for(sample, 24)
            if self._covers(chosen, sample):
                continue                    # the shim found a face: fine
            # The shim cannot draw it. Is that this host's fault or ours?
            for path in installed:
                try:
                    face = ImageFont.truetype(path, 24)
                except (OSError, IOError, ValueError):
                    continue
                if self._covers(face, sample):
                    gaps.append((script, sample, os.path.basename(path)))
                    break
        self.assertEqual(
            [], gaps,
            "this host has a face for these scripts and pilfont did not "
            "find it -- add it to _CANDIDATES: %s"
            % "; ".join("%s (%r) is covered by %s" % g for g in gaps))

class TestHostFontsInsideAFlatpak(unittest.TestCase):
    """Pillow does not use fontconfig, so a Flatpak sees the runtime's fonts
    and not the user's.

    Measured against the shipped 3.0.0 Flatpak: the runtime carries 95 font
    files and **no CJK, Thai or Indic face at all**, while the host's were
    bind-mounted at `/run/host/fonts` where Pillow never looks. Chinese,
    Japanese, Korean, Thai and Hindi libraries were a screen of boxes, and
    the font that would have drawn them was on the disk the whole time.

    Both halves are tested here without needing a sandbox: that a candidate
    resolves by **basename** under the host tree, and that a host which is
    not a Flatpak never walks anything.
    """

    def _real_font(self):
        from PIL import ImageFont

        for name in pilfont._CANDIDATES["latin"]:
            try:
                return ImageFont.truetype(name, 20).path
            except (OSError, IOError):
                continue
        self.skipTest("no Latin face installed to stand in for a host font")

    def _fake_host(self, real, as_name):
        """A directory shaped like `/run/host/fonts`, holding ``real``
        under ``as_name`` in a nested subdirectory -- nested because the
        host's tree is (`opentype/noto/...`) and a flat scan would pass
        while the real thing failed."""
        import shutil
        import tempfile

        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        nested = os.path.join(root, "opentype", "noto")
        os.makedirs(nested)
        shutil.copyfile(real, os.path.join(nested, as_name))
        self.addCleanup(setattr, pilfont, "_HOST_FONT_DIRS",
                        pilfont._HOST_FONT_DIRS)
        self.addCleanup(pilfont.clear_cache)
        pilfont._HOST_FONT_DIRS = (root,)
        pilfont.clear_cache()
        return root

    def test_a_candidate_resolves_by_basename_under_the_host_tree(self):
        """The candidate names a path that does not exist here -- exactly
        what `/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc` is
        inside the sandbox -- and the file it names is on the host."""
        real = self._real_font()
        self._fake_host(real, "JmsHostOnly-Regular.ttf")

        saved = list(pilfont._CANDIDATES["cjk"])
        savedb = list(pilfont._BOLD["cjk"])
        self.addCleanup(pilfont._CANDIDATES.__setitem__, "cjk", saved)
        self.addCleanup(pilfont._BOLD.__setitem__, "cjk", savedb)
        pilfont._CANDIDATES["cjk"] = [
            "/nonexistent/runtime/tree/JmsHostOnly-Regular.ttf"]
        pilfont._BOLD["cjk"] = []
        pilfont.clear_cache()

        got = pilfont.font("cjk", 20)
        self.assertIsNotNone(getattr(got, "path", None),
                             "fell back to Pillow's bitmap default")
        self.assertEqual(os.path.basename(str(got.path)),
                         "JmsHostOnly-Regular.ttf",
                         "the host's copy was not found; got %s" % got.path)

    def test_a_host_that_is_not_a_flatpak_walks_no_directory(self):
        """Off-Flatpak this must cost nothing, and "nothing" is about
        directories walked -- not about whether the index object exists.

        The first version asserted `_host_index is None` after resolving a
        Latin string, which passed on Linux for an accidental reason: the
        first Latin candidate (`DejaVuSans.ttf`) loads there, so the
        generator was never advanced. **On Windows it does not exist**, so
        the lookup is reached and the index is built -- empty, because the
        `/run/host` directories are not there. That is three `isdir` calls
        once per process and is the correct behaviour; the assertion was
        wrong, not the code.
        """
        self.addCleanup(setattr, pilfont, "_HOST_FONT_DIRS",
                        pilfont._HOST_FONT_DIRS)
        self.addCleanup(pilfont.clear_cache)
        pilfont._HOST_FONT_DIRS = ("/nonexistent/run/host/fonts",)
        pilfont.clear_cache()
        pilfont.font_for("Blade Runner 2049", 20)
        self.assertFalse(
            pilfont._host_fonts(),
            "a host with no /run/host font directory indexed something")

    def test_the_index_is_not_built_while_a_candidate_still_loads(self):
        """The laziness itself, pinned platform-independently.

        `_resolutions` is a generator whose second yield does the walking,
        so a candidate that loads must leave it unreached. Asserted against
        a first candidate that is known to load *here*, rather than against
        whichever name happens to work on the author's machine.
        """
        real = self._real_font()
        self._fake_host(real, "JmsHostOnly-Regular.ttf")

        saved = list(pilfont._CANDIDATES["latin"])
        savedb = list(pilfont._BOLD["latin"])
        self.addCleanup(pilfont._CANDIDATES.__setitem__, "latin", saved)
        self.addCleanup(pilfont._BOLD.__setitem__, "latin", savedb)
        pilfont._CANDIDATES["latin"] = [real]      # an absolute path that IS here
        pilfont._BOLD["latin"] = []
        pilfont.clear_cache()

        got = pilfont.font_for("Blade Runner 2049", 20)
        self.assertEqual(str(getattr(got, "path", "")), real)
        self.assertIsNone(
            pilfont._host_index,
            "the host tree was indexed even though the first candidate "
            "loaded, so every host would pay for the walk")

    def test_the_index_is_empty_rather_than_absent_when_there_is_no_host(self):
        """`_host_fonts` must answer, not raise, when the directories are
        not there -- it is on the path of every failed candidate."""
        self.addCleanup(setattr, pilfont, "_HOST_FONT_DIRS",
                        pilfont._HOST_FONT_DIRS)
        self.addCleanup(pilfont.clear_cache)
        pilfont._HOST_FONT_DIRS = ("/nonexistent/run/host/fonts",)
        pilfont.clear_cache()
        self.assertEqual({}, pilfont._host_fonts())

class TestBucketBookkeeping(unittest.TestCase):
    """The tables that have to stay in step with each other.

    Both of these existed as implicit assumptions and both broke the moment
    nine scripts were added: one test keyed a dict by script name and called
    `getmask(None)` for anything new, and the other silently tested a subset.
    """

    def test_every_bucket_has_a_sample(self):
        missing = sorted(set(pilfont._CANDIDATES) - set(SCRIPT_SAMPLE))
        self.assertEqual(
            [], missing,
            "these buckets have no entry in SCRIPT_SAMPLE, so the coverage "
            "and inventory tests silently skip them: %s" % missing)

    def test_no_sample_is_for_a_bucket_that_does_not_exist(self):
        extra = sorted(set(SCRIPT_SAMPLE) - set(pilfont._CANDIDATES))
        self.assertEqual([], extra,
                         "SCRIPT_SAMPLE names buckets that are gone: %s"
                         % extra)

    def test_every_sample_resolves_the_bucket_it_is_filed_under(self):
        """A sample under the wrong key makes both tests assert about the
        wrong script while still passing."""
        for script, (ch, text) in sorted(SCRIPT_SAMPLE.items()):
            if script == "emoji":
                # `script_of` deliberately never answers emoji; the
                # character still must.
                self.assertEqual("emoji", pilfont.script_of_char(ord(ch)))
                continue
            self.assertEqual(script, pilfont.script_of_char(ord(ch)),
                             "%r is not a %s character" % (ch, script))
            self.assertEqual(script, pilfont.script_of(text),
                             "%r does not resolve %s" % (text, script))

    def test_every_band_script_is_a_bucket_with_candidates(self):
        """A range in `_BAND_SCRIPTS` naming a bucket with no candidate list
        resolves the Latin face and draws boxes -- which is the state all
        nine of these scripts were in before they had ranges."""
        for lo, hi, script in pilfont._BAND_SCRIPTS:
            self.assertIn(script, pilfont._CANDIDATES,
                          "band %04X-%04X names %r, which has no candidates"
                          % (lo, hi, script))
            self.assertTrue(pilfont._CANDIDATES[script],
                            "%r has an empty candidate list" % script)

    def test_the_band_gate_covers_every_band_range(self):
        """The gate in `script_of_char` is a single hardcoded comparison in
        front of the table. A range added outside it is unreachable, and
        nothing else would say so.
        """
        for lo, hi, script in pilfont._BAND_SCRIPTS:
            for cp in (lo, hi):
                self.assertEqual(
                    script, pilfont.script_of_char(cp),
                    "U+%04X is in the %r range but the band gate does not "
                    "reach it" % (cp, script))

    def test_the_band_does_not_swallow_thai_or_devanagari(self):
        """Both sit inside the band and are answered before it. If the gate
        ever moved above them they would resolve the wrong bucket."""
        for cp in (0x0E00, 0x0E7F):
            self.assertEqual("thai", pilfont.script_of_char(cp))
        for cp in (0x0900, 0x097F):
            self.assertEqual("devanagari", pilfont.script_of_char(cp))

class TestAnRtlLineCarriesWhatIsInIt(unittest.TestCase):
    """An RTL line gets ONE face, so that face has to cover the whole line.

    12.1 chose Noto Arabic's 737/773 presentation forms over having any
    Latin, and said so: *"that is the wrong three quarters to give up for
    the occasional Latin word."* **That trade was real when one face had to
    serve every Arabic line, and coverage-based selection retired it** --
    the choice is now per line, so a line with a Latin word in it can take
    a face that carries both while every other Arabic line keeps Noto.

    Measured 2026-09-08: `FreeSerif` joins Arabic (its advance for مسلسل
    drops from 103 to 70 under Raqm, which is joining) and has full ASCII
    including brackets, at 345/773 presentation forms. So the fallback is a
    real Arabic face, not a Latin face with a few Arabic glyphs.

    Hebrew has always behaved this way for an accidental reason -- Liberation
    Sans happens to carry both -- and these tests make it deliberate for
    both scripts.
    """

    def _line_faces(self, text, size=26):
        """The faces `draw_text` will really use, and whether one covers
        the whole line."""
        fnt = pilfont.font_for(text, size)
        pieces, whole = pilfont._split(text, fnt, None)
        if whole is not None:
            return [(whole, text)]
        return [(face, chunk) for _script, chunk, face in pieces]

    def _tofu(self, text):
        """Characters the line's own face(s) cannot draw.

        **Asked of the face the LINE gets, not of a character drawn alone.**
        A single Latin character resolves the Latin face on its own, so a
        per-character `draw_text` reports no tofu for exactly the bug this
        class is about -- measured, and it cost a probe.
        """
        bad = []
        for face, chunk in self._line_faces(text):
            ref = face.getmask("\U000FFFFF", mode="L")
            rt = (ref.size, bytes(ref))
            for ch in chunk:
                if ch.isspace():
                    continue
                mask = face.getmask(ch, mode="L")
                if (mask.size, bytes(mask)) == rt:
                    bad.append(ch)
        return "".join(bad)

    def _needs_arabic_pair(self):
        """Skip unless this host both reproduces the gap and can fix it."""
        from PIL import ImageFont

        first = None
        for name in pilfont._CANDIDATES["arabic"]:
            try:
                face = ImageFont.truetype(name, 26)
            except (OSError, IOError):
                continue
            first = face
            break
        if first is None:
            self.skipTest("no Arabic face installed")
        ref = first.getmask("\U000FFFFF", mode="L")
        rt = (ref.size, bytes(ref))
        if all((lambda m: (m.size, bytes(m)) != rt)(
                first.getmask(c, mode="L")) for c in "Netflix()"):
            self.skipTest("this host's first Arabic face already has Latin, "
                          "so there is no gap to close (Windows is this)")

    def test_an_arabic_line_with_a_latin_word_draws_the_word(self):
        self._needs_arabic_pair()
        self.addCleanup(pilfont.clear_cache)
        pilfont.clear_cache()
        self.assertEqual(
            "", self._tofu("مسلسل Netflix الأصلي"),
            "the Latin word in an Arabic line is boxes, and the line's one "
            "face is the only one it gets")

    def test_an_arabic_line_keeps_its_brackets(self):
        self._needs_arabic_pair()
        self.addCleanup(pilfont.clear_cache)
        pilfont.clear_cache()
        # Noto Arabic HAS the digits and lacks the brackets -- measured, so
        # this is about "(" and ")" specifically and not about numerals.
        self.assertEqual("", self._tofu("مسلسل (2013) الجزء 2"),
                         "the brackets around the year are boxes")

    def test_a_pure_arabic_line_still_gets_the_best_arabic_face(self):
        """The control, and the reason this is a two-pass and not a
        reordering: giving up presentation forms is only acceptable on the
        lines that actually need the Latin. A pure Arabic line must keep
        whatever the candidate order prefers."""
        from PIL import ImageFont

        self.addCleanup(pilfont.clear_cache)
        pilfont.clear_cache()
        first = None
        for name in pilfont._CANDIDATES["arabic"]:
            try:
                ImageFont.truetype(name, 26)
            except (OSError, IOError):
                continue
            first = name
            break
        if first is None:
            self.skipTest("no Arabic face installed")
        faces = self._line_faces("مسلسل الحلقة الأولى")
        self.assertEqual(
            os.path.basename(str(getattr(faces[0][0], "path", ""))),
            os.path.basename(str(first)),
            "a pure Arabic line was moved off the preferred Arabic face")

    def test_a_hebrew_line_with_latin_and_punctuation_is_unchanged(self):
        """Hebrew already passed, by accident. It must keep passing, and
        for the same reason as before."""
        self.addCleanup(pilfont.clear_cache)
        pilfont.clear_cache()
        self.assertEqual("", self._tofu("הסרט הזה, משנת 2013."))

    def test_a_cjk_and_arabic_line_is_still_the_documented_loss(self):
        """The case this deliberately does NOT fix, asserted so that a
        later change cannot quietly claim it.

        No installed face covers Arabic and CJK (unifont aside, which is not
        a candidate and is not a UI face), so the line keeps its RTL face
        and the CJK degrades. Splitting it needs UAX#9 run reordering --
        whose paired-bracket rule is the fiddliest part of the algorithm and
        one of the very cases above -- so a subset would be wrong exactly
        where it mattered. jellyfin_mpv_shim/mpvtk/GUIDE.md section 12.1.
        """
        self.addCleanup(pilfont.clear_cache)
        pilfont.clear_cache()
        line = "進撃の巨人 مسلسل"
        faces = self._line_faces(line)
        self.assertEqual(1, len(faces), "an RTL line must be one face")
        arabic = "".join(c for c in line if pilfont.has_rtl(c))
        self.assertEqual("", self._tofu(line).replace(
            "".join(c for c in line if pilfont.script_of_char(ord(c)) == "cjk"),
            ""), "the Arabic itself must still be drawn")
        self.assertNotEqual("", arabic)

class TestKeycapSequences(unittest.TestCase):
    """``1️⃣`` is base + U+FE0F + U+20E3, and only a colour emoji face
    composes it.

    **Not a coverage fault, which is why the `.notdef` check cannot see
    it.** DejaVu *has* U+20E3 and draws it as a dotted enclosing box around
    the digit, so every "is this glyph missing" test says the line is fine
    while the sheet shows `1□ 2□`. The fault is that U+20E3 is in
    :data:`_JOINERS` and rides with the digit before it, which made the run
    "latin" and kept it off the only face that can compose it.

    Only U+20E3 is treated this way. A bare U+FE0F is deliberately left
    alone: it would move ``★️`` to the emoji face, and no colour face draws
    U+2605 -- putting #713's tofu straight back (see :data:`_EMOJI_RANGES`).
    """

    def _draw(self, text, font):
        from PIL import Image, ImageDraw

        img = Image.new("RGB", (120, 90), (0, 0, 0))
        pilfont.draw_text(ImageDraw.Draw(img), (2, 2), text, font,
                          fill=(255, 255, 255))
        return img.tobytes()

    def _direct(self, text, font):
        from PIL import Image, ImageDraw

        img = Image.new("RGB", (120, 90), (0, 0, 0))
        ImageDraw.Draw(img).text((2, 2), text, font=font,
                                 fill=(255, 255, 255))
        return img.tobytes()

    def setUp(self):
        self.addCleanup(pilfont.clear_cache)
        pilfont.clear_cache()
        if pilfont.font("emoji", 26) is pilfont.font("latin", 26):
            self.skipTest("no separate emoji face on this host")

    def test_the_run_is_not_drawn_by_the_latin_face(self):
        """The effect, not the face name: before the fix `draw_text` and
        the Latin face drew byte-identical pictures."""
        latin = pilfont.font("latin", 26)
        self.assertNotEqual(
            self._draw("1️⃣", pilfont.font_for("1️⃣", 26)),
            self._direct("1️⃣", latin),
            "the keycap is still drawn exactly as the Latin face draws it")

    def test_the_words_around_it_stay_on_their_own_face(self):
        """The half that a naive fix breaks: the keycap's base has to be
        peeled off the run it joined, or "Season 1️⃣" draws "Season " in a
        109px colour-emoji face."""
        parts = pilfont.runs("Season 1️⃣")
        self.assertEqual(["latin", "emoji"], [script for script, _c in parts],
                         "got %r" % (parts,))
        self.assertEqual("Season ", parts[0][1])
        self.assertEqual("1️⃣", parts[1][1])

    def test_two_keycaps_in_a_row_are_one_run(self):
        parts = pilfont.runs("1️⃣2️⃣")
        self.assertEqual(["emoji"], [script for script, _c in parts],
                         "got %r" % (parts,))

    def test_a_keycap_with_nothing_before_it_does_not_crash(self):
        self.assertIsInstance(pilfont.runs("⃣"), list)
        self.assertIsInstance(pilfont.runs("️⃣"), list)

    def test_a_star_with_a_variation_selector_stays_on_the_symbol_face(self):
        """The #713 guard. U+FE0F alone must not reroute anything."""
        parts = pilfont.runs("★️")
        self.assertEqual(["symbol"], [script for script, _c in parts],
                         "a variation selector moved the star off the "
                         "symbol face, which is #713 again: %r" % (parts,))

class TestEmojiTable(unittest.TestCase):
    """The classifier half of F31, and the regression it must not cause.

    Everything astral is safe to move by construction -- the CJK catch-all
    that owns it today draws none of it (NotoSansCJK covers 0 of
    U+1F300-1F5FF, msgothic 0 of every emoji block, measured) -- so these
    guard the BMP half, where the codepoints being moved *are* currently
    drawn by a face that has them.
    """

    def test_the_713_marks_are_not_swept_up_as_emoji(self):
        """The whole reason the BMP half of the table is a list of small
        ranges and not the symbol blocks it sits inside.

        Measured: U+2605 is .notdef in BOTH colour faces -- NotoColorEmoji
        and seguiemj -- so calling it emoji is calling it tofu, which is
        exactly the bug #713 fixed.
        """
        for cp in (0x2605, 0x2713, 0x25B6, 0x266A, 0x2764, 0x2600):
            self.assertEqual(pilfont.script_of_char(cp), "symbol",
                             "U+%04X left the symbol face" % cp)

    def test_the_emoji_presentation_marks_do_reach_the_emoji_face(self):
        for cp in (0x2B50, 0x2705, 0x274C, 0x2728, 0x26BD, 0x231A):
            self.assertEqual(pilfont.script_of_char(cp), "emoji",
                             "U+%04X did not reach the emoji face" % cp)

    def test_the_astral_pictographs_leave_the_cjk_catch_all(self):
        for cp in (0x1F3AC, 0x1F600, 0x1F680, 0x1F9E0, 0x1FA79, 0x1F1FA,
                   0x1F7E2):
            self.assertEqual(pilfont.script_of_char(cp), "emoji",
                             "U+%05X is still CJK's" % cp)

    def test_the_astral_symbol_blocks_leave_it_too(self):
        """Found while fixing F31, same catch-all. Measured: Symbols2 draws
        all of these and the CJK face draws none of them."""
        for cp in (0x1F0A1, 0x1F660, 0x1F810, 0x1FA00, 0x1FB00, 0x1F7A0):
            self.assertEqual(pilfont.script_of_char(cp), "symbol",
                             "U+%05X is still CJK's" % cp)

    def test_the_enclosed_alphanumerics_stay_with_the_cjk_face(self):
        """The block U+1F100-1F2FF is *mostly* CJK's and is picked at, not
        moved: U+1F110 is .notdef in both colour faces and drawn by
        NotoSansCJK, while U+1F192 next door is the other way round."""
        self.assertEqual(pilfont.script_of_char(0x1F110), "cjk")
        self.assertEqual(pilfont.script_of_char(0x1F202), "emoji")
        self.assertEqual(pilfont.script_of_char(0x1F192), "emoji")

    def test_no_codepoint_is_claimed_by_two_tables(self):
        """The tables overlap by block -- U+2B50 sits inside the symbol
        range U+2B00-2BFF -- so the ORDER of the tests in `script_of_char`
        is what separates them. That is invisible at the call site and
        would fail silently if a range were ever added to the wrong one.
        """
        symbols = {cp for lo, hi in pilfont._SYMBOL_RANGES
                   for cp in range(lo, hi + 1)}
        symbols |= {cp for lo, hi in pilfont._ASTRAL_SYMBOL_RANGES
                    for cp in range(lo, hi + 1)}
        for lo, hi in pilfont._EMOJI_RANGES:
            for cp in range(lo, hi + 1):
                if cp in symbols:
                    self.assertEqual(
                        pilfont.script_of_char(cp), "emoji",
                        "U+%05X is in both tables and the symbol one won"
                        % cp)

    #: Shipped by Debian's `unicode-data`. Present on this box, and the
    #: only *authoritative* check of the table there is -- the font-based
    #: one below can only prove a codepoint is drawable, not that Unicode
    #: calls it emoji-presentation.
    EMOJI_DATA = "/usr/share/unicode/emoji/emoji-data.txt"

    def test_the_table_is_unicodes_emoji_presentation_set(self):
        """Against UTS #51 itself, not against a font.

        The BMP half of `_EMOJI_RANGES` was typed in from memory, and the
        font-coverage test below cannot catch a wrong *inclusion*: Noto
        Color Emoji's cmap is the `Emoji` property, a superset, so a
        codepoint that is `Emoji=Yes, Emoji_Presentation=No` passes it and
        still draws in colour where Unicode says text.

        The astral whole blocks are deliberately coarser than the property
        and are excluded here — see `_EMOJI_RANGES`.
        """
        import os

        if not os.path.exists(self.EMOJI_DATA):
            self.skipTest("no local UTS #51 emoji-data.txt (unicode-data)")
        expected = set()
        with open(self.EMOJI_DATA, encoding="utf-8") as fh:
            for line in fh:
                body = line.split("#", 1)[0].strip()
                if not body or ";" not in body:
                    continue
                field, prop = (part.strip() for part in body.split(";", 1))
                if prop != "Emoji_Presentation":
                    continue
                if ".." in field:
                    lo, hi = (int(part, 16) for part in field.split(".."))
                else:
                    lo = hi = int(field, 16)
                expected.update(cp for cp in range(lo, hi + 1)
                                if cp <= 0xFFFF)
        ours = {cp for lo, hi in pilfont._EMOJI_RANGES
                for cp in range(lo, hi + 1) if cp <= 0xFFFF}
        self.assertEqual(
            sorted(ours - expected), [],
            "not Emoji_Presentation, so these draw in colour where Unicode "
            "says text: %s"
            % " ".join("U+%04X" % cp for cp in sorted(ours - expected)))
        self.assertEqual(
            sorted(expected - ours), [],
            "Emoji_Presentation and missing from the table, so these draw "
            "monochrome: %s"
            % " ".join("U+%04X" % cp for cp in sorted(expected - ours)))

    def test_the_bmp_table_is_only_codepoints_a_colour_face_has(self):
        """The transcription guard.

        The BMP half of `_EMOJI_RANGES` is Unicode's Emoji_Presentation
        list, typed in by hand, and a codepoint wrongly included is a glyph
        moved from a face that draws it to one that does not -- silently,
        and only on the hosts that have the emoji font. So it is checked
        against the font rather than trusted.
        """
        face = self._colour_face()
        if face is None:
            self.skipTest("no colour emoji face installed on this host")
        missing = [cp for lo, hi in pilfont._EMOJI_RANGES
                   for cp in range(lo, hi + 1) if cp < 0x10000
                   and self._tofu(face, chr(cp))]
        self.assertEqual(missing, [],
                         "not drawn by %r: %s"
                         % (pilfont._resolved.get(("emoji", False)),
                            " ".join("U+%04X" % cp for cp in missing)))

    def _colour_face(self):
        """The emoji face, but only when it really is one: `font()` falls
        through to the symbol chain where no emoji font is installed, and
        that face measures nothing about this table."""
        face = pilfont.font("emoji", 28)
        name = pilfont._resolved.get(("emoji", False))
        if name is None or name not in pilfont._CANDIDATES["emoji"]:
            return None
        return face

    def _tofu(self, face, text):
        from PIL import Image, ImageDraw

        def shot(s):
            size = getattr(face, "size", 28)
            img = Image.new("RGBA", (size * 3, size * 3), (0, 0, 0, 0))
            ImageDraw.Draw(img).text((2, 2), s, font=face,
                                     fill=(255, 255, 255, 255),
                                     embedded_color=True)
            return img.tobytes()

        # U+FFFF is a noncharacter: no font maps it, so it is this face's
        # .notdef and anything drawing the same is not drawn at all.
        return shot(text) == shot("￿")


class TestEmojiIsNeverAWholeStringsFace(unittest.TestCase):
    """`script_of` must not answer "emoji", and the reason is metrics.

    Its answer reserves a line's height and picks a whole book's face. A
    colour-emoji face is very often available at one pixel size only --
    NotoColorEmoji at 109 -- so that answer would be five times too tall.
    """

    def test_a_string_of_nothing_but_emoji_answers_the_symbol_face(self):
        self.assertEqual(pilfont.script_of("\U0001F3AC"), "symbol")
        self.assertEqual(pilfont.script_of("\U0001F3AC \U0001F37F"), "symbol")

    def test_an_emoji_does_not_outrank_words_or_a_real_script(self):
        self.assertEqual(pilfont.script_of("\U0001F3AC Movie Night"), "latin")
        self.assertEqual(pilfont.script_of("\U0001F3AC 進撃の巨人"), "cjk")
        self.assertEqual(pilfont.script_of("\U0001F3AC مسلسل"), "arabic")

    def test_the_face_a_caller_gets_is_the_size_it_asked_for(self):
        """The property the rule above exists for, asserted rather than
        inferred: whatever `script_of` answers, the face that answer
        resolves to has to have the metrics of the size requested."""
        for text in ("\U0001F3AC", "\U0001F3AC Movie", "★", "Plain"):
            font = pilfont.font_for(text, 20)
            ascent, descent = font.getmetrics()
            self.assertLess(ascent + descent, 20 * 2,
                            "%r resolved a face with a %dpx body"
                            % (text, ascent + descent))


class TestEmojiRuns(unittest.TestCase):
    def setUp(self):
        from PIL import Image, ImageDraw

        self.img = Image.new("RGBA", (400, 60), (0, 0, 0, 0))
        self.draw = ImageDraw.Draw(self.img)
        self.font = pilfont.font("latin", 20)

    def test_an_emoji_is_its_own_run(self):
        self.assertEqual(
            pilfont.runs("Movie \U0001F3AC 2024"),
            [("latin", "Movie "), ("emoji", "\U0001F3AC"),
             ("latin", " 2024")])

    def test_a_zwj_sequence_stays_in_one_run(self):
        """A run boundary is a separate draw call and shaping does not
        cross one, so splitting at the joiner draws two emoji where the
        font has a single glyph."""
        self.assertEqual(pilfont.runs("\U0001F469‍\U0001F4BB"),
                         [("emoji", "\U0001F469‍\U0001F4BB")])
        self.assertEqual(pilfont.runs("⭐️"),
                         [("emoji", "⭐️")])

    def test_a_space_after_an_emoji_is_not_an_emoji_wide_space(self):
        """Measured, not asserted about run shape: a colour-emoji face
        advances a full em and a bit for U+0020 (135.7 of NotoColorEmoji's
        109px em against DejaVu's 6.4 at 20px), so leaving the space in the
        emoji run put a four-space hole in the middle of every caption
        carrying one."""
        space = self.draw.textlength(" ", font=self.font)
        with_gap = pilfont.text_length(self.draw, "\U0001F3AC A", self.font)
        tight = pilfont.text_length(self.draw, "\U0001F3ACA", self.font)
        # A delta, not places=3. What is compared is the advance of " A"
        # minus "A" against the advance of " " alone, and a shaper does not
        # promise those agree to the 1/64px: measured 5.984375 against 6.0
        # on Windows, where Pillow has no Raqm and lays out glyph by glyph.
        # The bug this guards is a 25px space against a 6px one.
        self.assertAlmostEqual(with_gap - tight, space, delta=0.5)

    def test_measuring_and_drawing_split_the_same_way(self):
        """The two have to agree or a caption is ellipsized against a width
        it is not drawn at. Both go through `_split`; this is the assertion
        that they still do."""
        for text in ("Movie \U0001F3AC 2024", "\U0001F3AC", "★\U0001F3AC",
                     "進撃 \U0001F600 (2013)", "plain text"):
            self.assertAlmostEqual(
                pilfont.text_length(self.draw, text, self.font),
                pilfont.length(text, self.font), places=3,
                msg=repr(text))


class TestFixedStrikeFaces(unittest.TestCase):
    """A face that only loads at its own pixel size.

    `NotoColorEmoji.ttf` is a CBDT bitmap face with a single 109px strike
    and raises OSError at every other size. Adding it to the candidate list
    and stopping there is the fix that changes nothing: `truetype(name, 20)`
    fails, the loop moves on, and the run lands back on a face with no
    emoji in it.
    """

    def _emoji(self, size=20):
        face = pilfont.font("emoji", size)
        name = pilfont._resolved.get(("emoji", False))
        if name is None or name not in pilfont._CANDIDATES["emoji"]:
            self.skipTest("no emoji face installed on this host")
        return face

    def test_the_strike_is_found_rather_than_the_face_being_skipped(self):
        face = self._emoji()
        self.assertEqual(getattr(face, "_jms_size", None), 20)
        self.assertTrue(getattr(face, "_jms_native", None),
                        "the face was not told what size it opened at")

    def test_a_scalable_face_needs_no_scaling(self):
        """The no-op half. Every face that loads at the size asked for --
        which is all of them but the bitmap emoji ones -- must come back
        with a scale of exactly 1.0, or every path below changes for text
        that was never broken."""
        for script in ("latin", "cjk", "symbol", "hebrew", "arabic"):
            self.assertEqual(pilfont._scale_of(pilfont.font(script, 20)), 1.0,
                             "%s picked up a scale" % script)

    def test_an_emoji_is_measured_at_the_size_asked_for(self):
        """A 109px strike measures 135.7px for one emoji. Unscaled, a
        two-emoji caption would be ellipsized to nothing and a banner would
        be laid out around a 270px rating."""
        face = self._emoji()
        from PIL import Image, ImageDraw

        draw = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
        width = pilfont.text_length(draw, "\U0001F3AC",
                                    pilfont.font("latin", 20))
        self.assertLess(width, 20 * 2.5,
                        "one 20px emoji measured %.1fpx" % width)
        self.assertGreater(width, 20 * 0.5)


class TestEmojiDrawing(unittest.TestCase):
    def setUp(self):
        face = pilfont.font("emoji", 20)
        name = pilfont._resolved.get(("emoji", False))
        if name is None or name not in pilfont._CANDIDATES["emoji"]:
            self.skipTest("no emoji face installed on this host")
        self.emoji_face = face
        self.font = pilfont.font("latin", 20)

    def _row_ink(self, text):
        """Which rows of a strip of latin text have ink in them."""
        from PIL import Image, ImageDraw

        img = Image.new("L", (300, 60), 0)
        draw = ImageDraw.Draw(img)
        pilfont.draw_text(draw, (4, 10), text, self.font, fill=255)
        return {y for y in range(60)
                if any(img.getpixel((x, y)) for x in range(4, 60))}

    def test_an_emoji_later_in_the_line_does_not_move_the_words(self):
        """The scaled-metrics property, over the part of the line the emoji
        is not in. A 109px face's ascent picked as the line's would put the
        latin text five lines down; asserting on the emoji's own rows would
        not have caught that, because the emoji moves with it.
        """
        self.assertEqual(self._row_ink("Movie Night"),
                         self._row_ink("Movie Night \U0001F3AC"))

    def _ink_box(self, text, size=20):
        from PIL import Image, ImageDraw

        img = Image.new("RGBA", (400, 300), (0, 0, 0, 0))
        pilfont.draw_text(ImageDraw.Draw(img), (4, 4), text,
                          pilfont.font("latin", size),
                          fill=(255, 255, 255, 255))
        return img.getbbox()

    def test_a_lone_emoji_is_drawn_at_the_size_it_was_asked_for(self):
        """The `_split` exclusion, asserted on the *size* of what lands.

        A one-run string normally goes straight to `draw.text` with the
        face the run resolved -- and for a bitmap-strike emoji face that
        face is 109px, so a tile showing nothing but an emoji drew it five
        times over its caption. Comparing against what the Latin face would
        have drawn does not see this: both answers differ from that one.
        """
        box = self._ink_box("\U0001F3AC")
        self.assertIsNotNone(box, "nothing was drawn at all")
        self.assertLess(box[3] - box[1], 20 * 2,
                        "a 20px emoji drew %dpx tall" % (box[3] - box[1]))

    def test_it_scales_with_the_size_asked_for(self):
        """Over three sizes, because one size cannot tell a scaled face
        from a fixed one that happens to look right."""
        heights = [self._ink_box("\U0001F3AC", size)[3]
                   - self._ink_box("\U0001F3AC", size)[1]
                   for size in (14, 28, 56)]
        self.assertEqual(heights, sorted(heights))
        self.assertLess(heights[0], heights[2],
                        "the emoji is the same size whatever is asked for")

    def test_a_greyscale_plate_gets_a_greyscale_emoji_not_an_exception(self):
        """The branch Linux cannot reach on its own.

        `embedded_color` is refused by Pillow on anything but RGB and RGBA
        (`ValueError: Embedded color supported only in RGB and RGBA
        modes`), and the run only reaches that call when the emoji face
        loads at the size asked for. On this host it does not -- the strike
        sends it through `_draw_scaled` and its own RGBA scratch -- so the
        whole suite was green here while every L-mode draw raised on
        Windows, where seguiemj is COLR-outlined. Forcing a *scalable*
        emoji face is what puts this box on the same path.
        """
        from PIL import Image, ImageDraw, ImageFont

        scalable = None
        for name in ("NotoEmoji-Regular.ttf",
                     "/usr/share/fonts/truetype/noto/NotoEmoji-Regular.ttf",
                     "Symbola.ttf",
                     "/usr/share/fonts/truetype/ancient-scripts/"
                     "Symbola_hint.ttf",
                     "seguiemj.ttf"):
            try:
                ImageFont.truetype(name, 20)
            except OSError:
                continue
            scalable = name
            break
        if scalable is None:
            self.skipTest("no emoji face that loads at an arbitrary size")

        saved = list(pilfont._CANDIDATES["emoji"])
        self.addCleanup(pilfont.clear_cache)
        self.addCleanup(pilfont._CANDIDATES.__setitem__, "emoji", saved)
        pilfont._CANDIDATES["emoji"] = [scalable]
        pilfont.clear_cache()
        self.assertEqual(pilfont._scale_of(pilfont.font("emoji", 20)), 1.0,
                         "the forced face still needs scaling, so this test "
                         "is not on the path it is named after")
        for mode, fill in (("L", 255), ("RGB", (255, 255, 255)),
                           ("RGBA", (255, 255, 255, 255))):
            with self.subTest(mode=mode):
                img = Image.new(mode, (200, 60))
                pilfont.draw_text(ImageDraw.Draw(img), (4, 10),
                                  "Movie \U0001F600", pilfont.font("latin", 20),
                                  fill=fill)
                self.assertIsNotNone(img.getbbox(), "nothing was drawn")

    def test_an_emoji_is_drawn_in_its_own_colours(self):
        """`embedded_color`, which is the difference between an emoji and a
        silhouette of one.

        Whether this host *can* show colour is decided from the face, not
        from the drawing under test: asking the output would let a
        `draw_text` that lost `embedded_color` skip itself, which is how
        this test passed a mutation that removed exactly that.
        """
        from PIL import Image, ImageDraw

        def hues(drawer):
            img = Image.new("RGBA", (80, 60), (0, 0, 0, 0))
            drawer(ImageDraw.Draw(img))
            return {px[:3] for px in img.get_flattened_data() if px[3] > 200}

        native = hues(lambda d: d.text(
            (4, 4), "\U0001F600", font=self.emoji_face,
            fill=(255, 255, 255, 255), embedded_color=True))
        if not any(r != g or g != b for r, g, b in native):
            self.skipTest("the emoji face on this host is monochrome")
        drawn = hues(lambda d: pilfont.draw_text(
            d, (4, 4), "\U0001F600", self.font, fill=(255, 255, 255, 255)))
        self.assertTrue(any(r != g or g != b for r, g, b in drawn),
                        "drawn as a silhouette of the fill colour")

    def test_the_run_after_an_emoji_starts_where_it_was_measured_to(self):
        """Drawing advances by the *scaled* width. Unscaled, everything
        after the first emoji in a caption is drawn off the end of the
        tile -- and the caption still measures as fitting, because
        measuring is the half that was already right."""
        from PIL import Image, ImageDraw

        img = Image.new("L", (400, 60), 0)
        draw = ImageDraw.Draw(img)
        pilfont.draw_text(draw, (4, 10), "\U0001F3AC End", self.font, fill=255)
        columns = [x for x in range(400)
                   if any(img.getpixel((x, y)) for y in range(60))]
        self.assertTrue(columns)
        self.assertLess(
            max(columns),
            4 + pilfont.text_length(draw, "\U0001F3AC End", self.font) + 6)


if __name__ == "__main__":
    unittest.main()
