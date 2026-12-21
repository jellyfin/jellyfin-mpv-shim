"""Markdown in overviews (#863): parsed, drawn without the markup, and a
long one collapsed on the detail page behind Show more.

The newline cases are the owner's (2026-11-08), as agreed one by one; the
fixtures are the #863 spike's (.git/plan/2026-11-07-backlog-sweep/
spike-863.md), which photographed every one of them.
"""

# Run as a script, this is what puts the repo root on sys.path -- without
# it `jellyfin_mpv_shim` resolves to whatever is pip-installed. A no-op
# under `discover`; tests/test_module_paths.py is the guard.
if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))

import sys
import unittest
from unittest import mock

sys.argv = [sys.argv[0]]      # importing the shim reaches args.get_args()

from jellyfin_mpv_shim.mpvtk_browser.app import MpvtkBrowser  # noqa: E402
from jellyfin_mpv_shim.mpvtk_browser.components import (  # noqa: E402
    chrome, overview_md as md)

from jellyfin_mpv_shim.conf import settings  # noqa: E402
from tests._shell_harness import (  # noqa: E402
    FakeController, FakeSource, _SyncPool, build_scene, ids)

LONG = "\n\n".join([
    "**Part one.** " + " ".join(
        ["The harbour town of Saint Elmo had kept its lamp lit for two "
         "hundred years, and for two hundred years the lamp had kept "
         "the town."] * 4),
    "*Part two.* " + " ".join(
        ["When the ledger appears, the keeper reads names of sailors "
         "not yet born, of ships whose keels are still trees."] * 4),
    "## Part three\n" + " ".join(
        ["Nothing about the storm is natural, and nobody in the town "
         "will say so out loud."] * 5),
    "- Runtime: 2h 14m\n- Language: Gaelic, English\n- Colour",
    " ".join(["The final act takes place almost entirely in the lamp "
              "room."] * 6),
])


def lines(text):
    """Each block as (kind, marker, lines)."""
    return [(b.kind, b.marker, b.lines) for b in md.parse(text)]


class NewlineRuleTest(unittest.TestCase):
    """A lone newline is a line break unless the text is hard-wrapped: a
    line ending without sentence punctuation, then one starting lowercase."""

    def para(self, text):
        blocks = md.parse(text)
        self.assertEqual(len(blocks), 1, blocks)
        return blocks[0].lines

    def test_a_label_and_its_lines_stay_lines(self):
        self.assertEqual(
            self.para("Episode guide:\nPart 1: The Arrival\nPart 2: The Ledger"),
            ["Episode guide:", "Part 1: The Arrival", "Part 2: The Ledger"])
        self.assertEqual(self.para("Starring:\nJohn Smith\nJane Doe"),
                         ["Starring:", "John Smith", "Jane Doe"])

    def test_a_hard_wrapped_sentence_joins(self):
        self.assertEqual(
            self.para("A lighthouse keeper finds a\nledger that should not "
                      "exist,\nand the island goes quiet."),
            ["A lighthouse keeper finds a ledger that should not exist, "
             "and the island goes quiet."])
        self.assertEqual(self.para("...ended in 1984,\nwhen the war began."),
                         ["...ended in 1984, when the war began."])

    def test_no_lowercase_signal_keeps_the_break(self):
        self.assertEqual(self.para("It was a dark night\nThe storm came in."),
                         ["It was a dark night", "The storm came in."])

    def test_cjk_never_joins(self):
        self.assertEqual(self.para("灯台守は\n帳簿を見つける"),
                         ["灯台守は", "帳簿を見つける"])

    def test_a_closing_quote_after_the_stop_still_ends_the_line(self):
        self.assertEqual(self.para('He said "go."\nthen left.'),
                         ['He said "go."', "then left."])

    def test_markdown_hard_breaks_always_break(self):
        self.assertEqual(
            self.para("Written by Ana Ruiz\\\nmusic by Tomas Berg  \nedited"),
            ["Written by Ana Ruiz", "music by Tomas Berg", "edited"])

    def test_a_blank_line_is_a_paragraph(self):
        self.assertEqual(lines("One.\n\n\n\nTwo."),
                         [("para", "", ["One."]), ("para", "", ["Two."])])


class MarkupTest(unittest.TestCase):
    def test_headings_lose_their_markers(self):
        self.assertEqual(
            [(b.kind, b.level, b.lines) for b in md.parse(
                "# Title\n## Synopsis\nBody.\n\nNotes\n-----\nShot in 31 days.")],
            [("heading", 1, ["Title"]), ("heading", 2, ["Synopsis"]),
             ("para", 0, ["Body."]), ("heading", 2, ["Notes"]),
             ("para", 0, ["Shot in 31 days."])])

    def test_lists(self):
        self.assertEqual(
            lines("- one\n* two\n+ three\n\n1. a\n2) b"),
            [("item", "•", ["one"]), ("item", "•", ["two"]),
             ("item", "•", ["three"]), ("item", "1.", ["a"]),
             ("item", "2.", ["b"])])

    def test_a_year_is_not_a_list(self):
        self.assertEqual(lines("1984. The year it all began."),
                         [("para", "", ["1984. The year it all began."])])

    def test_only_a_list_from_one_interrupts_prose(self):
        self.assertEqual(lines("It won the prize in\n2. place overall."),
                         [("para", "", ["It won the prize in",
                                        "2. place overall."])])

    def test_inline_markup_goes_and_its_text_stays(self):
        self.assertEqual(
            md.parse("A **bold** and *italic* and ***both*** and __under__ "
                     "and ~~struck~~ `code_span` [link](https://x/(y)) "
                     "<https://a.b> ![alt](p.jpg)")[0].lines,
            ["A bold and italic and both and under and struck code_span "
             "link https://a.b alt"])

    def test_intraword_underscores_and_escapes_survive(self):
        self.assertEqual(
            md.parse("file_name_v2 and snake_case \\*not emphasis\\*")[0].lines,
            ["file_name_v2 and snake_case *not emphasis*"])

    def test_quotes_and_rules(self):
        self.assertEqual(lines("> said once\n> said twice\n\n---\n\nAfter."),
                         [("quote", "", ["said once", "said twice"]),
                          ("para", "", ["After."])])

    def test_plain_prose_is_untouched(self):
        text = "A retired safecracker is pulled back for one last job."
        self.assertEqual(md.neutral(text), text)


class NeutralTest(unittest.TestCase):
    """What the cast screen draws: a string."""

    def test_blocks_and_tight_lists(self):
        self.assertEqual(
            md.neutral("## Guide\n- one\n- two\n\nAfter."),
            "Guide\n\n• one\n• two\n\nAfter.")


class OverviewTextTest(unittest.TestCase):
    def test_a_closed_p_is_a_paragraph_and_br_a_line(self):
        self.assertEqual(
            md.neutral(chrome.overview(
                {"Overview": "<p>One.<br>Two.</p><p>Three.</p>"})),
            "One.\nTwo.\n\nThree.")


class BudgetTest(unittest.TestCase):
    def test_a_long_overview_is_cut_to_the_budget(self):
        _node, cut = md.block(LONG, 18, 1000, max_lines=6)
        self.assertTrue(cut)

    def test_a_short_one_is_not(self):
        _node, cut = md.block("One line.", 18, 1000, max_lines=6)
        self.assertFalse(cut)

    def test_no_budget_never_cuts(self):
        _node, cut = md.block(LONG, 18, 1000)
        self.assertFalse(cut)


class TheBudgetCutsAndReportsIt(unittest.TestCase):
    def test_one_long_paragraph_is_reported_cut(self):
        """C4a: the commonest overview, one paragraph, was cut inside its
        own text and reported whole, so the page offered no Show more."""
        self.assertTrue(md.block("word " * 200, 18, 300, max_lines=6)[1])

    def test_a_block_with_no_line_left_is_cut_not_drawn_over(self):
        """C4b: the closing heading had 0.35 of a line left and drew a whole
        one (1.45) past the budget."""
        node, cut = md.block("## Head\n\nx\n\n# H2", 18, 1000, max_lines=4.6)
        self.assertTrue(cut)
        self.assertEqual(2, len(node.children), "the heading overshot")

    def test_the_first_block_always_gets_a_line(self):
        node, cut = md.block("# H1", 18, 1000, max_lines=0.5)
        self.assertEqual(1, len(node.children))


class TheHeadingIsScaledOnce(unittest.TestCase):
    def test_at_a_text_factor_the_heading_keeps_its_ratio(self):
        """C11: the resolved size went through text_size again, so the
        user's text factor applied twice (58 for 39 at 1.5)."""
        from jellyfin_mpv_shim.mpvtk import theme as tk

        self.addCleanup(tk.set_type_scale, None)
        tk.set_type_scale(factor=1.5)
        body = tk.text_size(18)
        node, _cut = md.block("# Head", 18, 1000)
        heading = node.children[0].children[0]
        self.assertEqual(round(body * 1.45), heading.size)


class QuotesAndBreaks(unittest.TestCase):
    def test_a_quote_interrupts_a_paragraph(self):
        """C19: CommonMark, and jellyfin-web."""
        self.assertEqual(md.neutral("foo\n> quoted line"),
                         "foo\n\nquoted line")

    def test_an_html_break_is_never_joined_as_a_wrap(self):
        """C12: a lowercase line after one with no sentence punctuation
        joins as a hard wrap, but `<br>` was the author's break."""
        self.assertEqual(
            md.neutral(chrome.overview(
                {"Overview": "Directed by someone<br>starring nobody"})),
            "Directed by someone\nstarring nobody")


class EveryStepIsLinear(unittest.TestCase):
    """Server-supplied text of any length, parsed on the scene-building
    path: there is no length cap. At this size a linear step takes under
    0.1 s and a quadratic one many seconds, so a loaded box blurs neither."""

    N = 200000
    LIMIT = 1.0

    def check(self, name, text, draw=md.neutral):
        import gc
        import time

        self.assertGreaterEqual(len(text), self.N * 0.9, name)
        # One collection over the whole suite's heap takes over a second.
        was = gc.isenabled()
        gc.disable()
        try:
            t0 = time.perf_counter()
            draw(text)
            took = time.perf_counter() - t0
        finally:
            if was:
                gc.enable()
        self.assertLess(took, self.LIMIT, "%s took %.2fs" % (name, took))

    @staticmethod
    def mix(*parts):
        """An equal share of each part, repeated."""
        k = EveryStepIsLinear.N // len(parts) + 1
        return "".join((p * k)[:k] for p in parts)

    def test_inline_marks(self):
        n = self.N
        for name, text in {
            "stars then a run of _": "*a " * (n // 4) + "_" * (n // 2),
            "a __|a~_|a_~~~": self.mix("a __", "a~_", "a_~~~"),
            "~~ _*|**__ |__** ": self.mix("~~ _*", "**__ ", "__** "),
            "*~~_ |_**a|~~*_": self.mix("*~~_ ", "_**a", "~~*_"),
            "*a": "*a " * (n // 3), "_a": "_a " * (n // 3),
            "~~a": "~~a " * (n // 4), "*": "*" * n, "_": "_" * n,
            "_ a _": "_" * (n // 3) + "a" + "_" * (n // 2 + n // 6),
            "nested *": "*a" * (n // 4) + "a*" * (n // 4),
            "**a*": "**a*" * (n // 4), "\\*": "\\*" * (n // 2),
        }.items():
            with self.subTest(name):
                self.check(name, text)

    def test_links_code_and_autolinks(self):
        n = self.N
        for name, text in {
            "[": "[" * n, "![": "![" * (n // 2), "[a](": "[a](" * (n // 4),
            "[a](x nested": "[a](x" * (n // 6) + ")" * (n // 6),
            "[a](x nested, titled":
                "[a](x" * (n // 6) + ' "t"' + ")" * (n // 6),
            "nested, one gap for all": "[a](x" * (n // 12) + " " * (n // 2)
                + "y z" + ")" * (n // 12),
            "nested, a gap each": "[a]( x" * (n // 9) + " y"
                + "  )" * (n // 9),
            "nested <": "[a](<" * (n // 6) + ")" * (n // 6),
            "nested <, one gap for all": "[a](<" * (n // 12) + ">"
                + " " * (n // 2) + "y z" + ")" * (n // 12),
            "nested (t)": "[a](x (" * (n // 9) + "))" * (n // 9),
            "quotes in links": '[1](x "a" ' * (n // 10),
            "titles": "[a](u 'b\\'c') " * (n // 14), "quotes": '"' * n,
            "openers in links": "[*a _b ~~c](u)" * (n // 14),
            "<http:": "<http:" * (n // 6 + 1), "one ` run": "a" + "`" * n,
            "` `` ```": "` `` ``` " * (n // 9),
            "` runs of every length": "".join(
                "`" * (i % 60 + 1) + "a" for i in range(n // 31)),
        }.items():
            with self.subTest(name):
                self.check(name, text)

    def test_blocks(self):
        n = self.N
        for name, text in {
            "hard-break spaces": "a" + " " * n + "x\nb",
            "heading spaces": "# a" + " " * n + "x",
            "lines joined": "\n".join(["word"] * (n // 5)),
            "items": "- a\n" * (n // 4), "quotes": "> a\n" * (n // 4),
            "almost a rule": "- " * (n // 2) + "x",
            "closing quotes": "a." + '"' * n + "\nb",
            "fences": "```\n~~~\n" * (n // 8), "one fence": "`" * n,
            "a fence and spaces": "```" + " " * n + "x",
        }.items():
            with self.subTest(name):
                self.check(name, text)

    def test_a_seeded_sample_of_random_shapes(self):
        import random

        rnd = random.Random(20261212)
        marks = "*_~[]()\\#>-.`!<: \na1\"\t"
        for i in range(40):
            parts = ["".join(rnd.choice(marks)
                             for _ in range(rnd.randint(1, 6)))
                     for _ in range(3)]
            text = (self.mix(*parts) if i % 2
                    else self.mix("".join(parts)))
            with self.subTest(parts=parts, mixed=bool(i % 2)):
                self.check(repr(parts), text)

    def test_the_step_before_the_parser(self):
        """chrome.overview strips HTML and BBCode with patterns of its own."""
        n = self.N
        for name, text in {
            "< br": "< br" + " " * n, "< br /": "< br /" + " " * n,
            "[url=": "[url=" * (n // 5), "</ p": "</ p" + " " * n,
            "<": "< " * (n // 2), "<a": "<a" + " " * n,
            "<a x=": "<a x=" * (n // 5), '<a x="': '<a x="' * (n // 6 + 1),
            "attributes": "<a" + " x=1" * (n // 4),
            "digits": "&#" + "1" * n,
        }.items():
            with self.subTest(name):
                self.check(name, text,
                           lambda s: chrome.overview({"Overview": s}))


class AsTheWebDrawsIt(unittest.TestCase):
    """What a doubtful mark draws, checked against jellyfin-web's own
    markdown-it. The rule where the two could differ is to leave the
    character: a stray `*` costs less than deleted text."""

    def check(self, cases):
        for text, want in cases:
            with self.subTest(text):
                self.assertEqual(want, md.neutral(text))

    def test_a_run_never_pairs_with_itself(self):
        self.check([
            ("The code is ___.", "The code is ___."),
            ("Dear _____, we regret", "Dear _____, we regret"),
            ("wow!!! ***", "wow!!! ***")])

    def test_marks_that_cross_or_do_not_match(self):
        self.check([("*a _b* c_", "a _b c_"), ("*a**b", "*a**b"),
                    ('a*"b"*c', 'a*"b"*c')])

    def test_a_link_needs_an_address(self):
        self.check([
            ("see [note](the appendix below)",
             "see [note](the appendix below)"),
            ("[a [b] c](u)", "a [b] c"), ("[a](u \"title\")", "a"),
            ("[](u)", "[](u)")])

    def test_each_way_to_write_the_address(self):
        for inside in ('u', ' u ', 'u  "t"', "u 't'", "u (t)", 'u "t" ',
                       ' u   (a t)  ', '<u>', '<u v>', '< >', '<u v> "t"',
                       ' <u v>  (t) ', 'u "a \\" b"', "u 'it\\'s'",
                       'u "it\'s"', 'u ""', '', ' ', 'u(v)', 'u_(v) "t"',
                       '/wiki/A_(b)'):
            self.check([("see [a](%s) now" % inside, "see a now"),
                        ("![a](%s)" % inside, "a")])
        for prose in ('the appendix', 'a b c', '<u v', '<u>v', '<u>"t"', '<u v> t',
                      'u "t', 'u t"', 'u (t', 'u (t) x', 'u "', 'u "t" x',
                      'see (p) and (q)', 'see "notes", then "appendix"',
                      'see "notes", then "appendix" ', "x 'a' b 'c'"):
            text = "see [a](%s) now" % prose
            self.check([(text, text)])

    def test_marks_inside_a_link_stay_inside(self):
        self.check([
            ("[Use *](https://example.org) notes*", "Use * notes*"),
            ("[a _b](u) c_ [d ~~e](u) f~~", "a _b c_ d ~~e f~~"),
            ("*a [b](u) c*", "a b c"), ("[*a*](u) *b*", "a b"),
            ("[a *b] c*", "[a b] c")])

    def test_a_fence_ends_on_its_own_kind(self):
        for mark, other in (("```", "~~~"), ("~~~", "```"),
                            ("````", "```"), ("~~~~~", "~~~~"),
                            ("```", "``` x"), ("```", "``")):
            with self.subTest(mark=mark, inside=other):
                text = "%s\nfirst\n%s\nlast\n%s\nafter *it*" % (
                    mark, other, mark + mark[0])
                self.assertEqual(
                    [("code", "", ["first", other, "last"]),
                     ("para", "", ["after it"])], lines(text))

    def test_the_marks_that_do_pair(self):
        self.check([("**bold**", "bold"), ("_snake_case_", "snake_case"),
                    ("2*3*4", "234"), ("__init__", "init")])

    def test_length_changes_nothing(self):
        """Over 8,000 characters were once drawn raw."""
        text = "## Head\nThe story opens on a\nnight without a moon.\n\n"
        text += "**Filler** line.\n" * 1000
        self.assertEqual(
            lines(text)[:2],
            [("heading", "", ["Head"]),
             ("para", "", ["The story opens on a night without a moon."])])
        self.assertNotIn("*", md.neutral(text))


class TextThatOnceRaised(unittest.TestCase):
    def test_a_character_code_past_pythons_digit_limit(self):
        huge = "&#" + "9" * 5000 + ";"
        self.assertEqual(
            "A " + huge + " & B",
            chrome.overview({"Overview": "A " + huge + " &amp; B"}))
        self.assertEqual("A", chrome.overview({"Overview": "&#65;"}))

    def test_nul_and_digits_are_text(self):
        for text in ("\x005\x00", "\x000\x00 `a`"):
            with self.subTest(text):
                self.assertEqual(text.replace("`", ""), md.neutral(text))


class UnderscoreEmphasisTest(unittest.TestCase):
    def test_an_underscore_inside_the_emphasis_is_text(self):
        self.assertEqual(md.neutral("_snake_case_"), "snake_case")
        self.assertEqual(md.neutral("__init_value__"), "init_value")
        self.assertEqual(md.neutral("_The file_name story_"),
                         "The file_name story")


class CodeSpanTest(unittest.TestCase):
    def test_a_span_closes_on_a_run_of_its_own_length(self):
        self.assertEqual(md.neutral("a ``x`y`` b"), "a x`y b")
        self.assertEqual(md.neutral("a ``x``` y"), "a ``x``` y")

    def test_its_contents_are_not_markup(self):
        self.assertEqual(md.neutral("`*not*` *yes*"), "*not* yes")


class AtxHeadingTest(unittest.TestCase):
    def test_a_closing_sequence_goes(self):
        self.assertEqual(lines("## Title ##"), [("heading", "", ["Title"])])
        self.assertEqual(lines("# C# #"), [("heading", "", ["C#"])])
        self.assertEqual(lines("# Title#"), [("heading", "", ["Title#"])])


class OverviewSource(FakeSource):
    def __init__(self, overview):
        super().__init__()
        self.overview = overview

    def get_item(self, server_uuid, item_id):
        item = super().get_item(server_uuid, item_id)
        item["Overview"] = self.overview
        return item


DETAIL = {"kind": "detail", "item_id": "m1", "server": "srv1"}


def texts(nodes):
    return " ".join(n.get("text") or "" for n in nodes)


class DetailShowMoreTest(unittest.TestCase):
    def browser(self, overview):
        b = MpvtkBrowser(app=None, source=OverviewSource(overview))
        b._pool = _SyncPool()
        b.controller = FakeController()
        b.server = "srv1"
        # Spied before the page exists: its context captures `invalidate`
        # when it is built, so a spy installed later sees nothing.
        self.repaints = []
        real = b.invalidate
        b.invalidate = lambda *a, **kw: (self.repaints.append(1),
                                         real(*a, **kw))
        b.nav_stack = [dict(DETAIL)]
        b._load_route(b.route)
        return b

    def test_a_long_overview_collapses_behind_show_more(self):
        b = self.browser(LONG)
        nodes, _h = build_scene(b)
        self.assertIn("ov-more", ids(nodes))
        self.assertNotIn("The final act", texts(nodes))
        self.assertIn("Show more", texts(nodes))

    def test_a_short_one_has_no_button(self):
        nodes, _h = build_scene(self.browser("One line."))
        self.assertNotIn("ov-more", ids(nodes))

    def test_show_more_expands_and_asks_for_a_repaint(self):
        b = self.browser(LONG)
        _n, h = build_scene(b)
        del self.repaints[:]
        h["ov-more"]["click"]()
        self.assertTrue(self.repaints, "Show more redrew nothing")
        nodes, h = build_scene(b)
        self.assertIn("The final act", texts(nodes))
        self.assertIn("Show less", texts(nodes))
        h["ov-more"]["click"]()
        nodes, _h = build_scene(b)
        self.assertNotIn("The final act", texts(nodes))

    def test_leaving_the_page_collapses_it_again(self):
        """Not remembered (owner): the next visit starts collapsed."""
        b = self.browser(LONG)
        _n, h = build_scene(b)
        h["ov-more"]["click"]()
        b._page_for(b.route).close()
        nodes, _h = build_scene(b)
        self.assertIn("Show more", texts(nodes))

    def test_one_long_paragraph_collapses_behind_show_more(self):
        """C4a on the page: most overviews are one paragraph."""
        nodes, _h = build_scene(self.browser(" ".join(
            ["The harbour town kept its lamp lit for two hundred years."]
            * 40)))
        self.assertIn("ov-more", ids(nodes))

    def test_the_markup_is_gone_on_the_page(self):
        nodes, _h = build_scene(self.browser("## Guide\n- **one**\n- two"))
        body = texts(nodes)
        self.assertNotIn("**", body)
        self.assertNotIn("##", body)
        self.assertIn("•", body)


PAGES = (
    ("detail", dict(DETAIL)),
    ("series", {"kind": "series", "server": "srv1", "item_id": "sr1",
                "title": "Show"}),
    ("season", {"kind": "season", "server": "srv1", "item_id": "se1",
                "series_id": "sr1", "title": "Season 1"}),
)


class EveryPageClampsTest(unittest.TestCase):
    """The clamp was the detail page's alone, so a season's markdown
    overview drew in full. Now one helper draws every overview."""

    def browser(self, route, overview):
        src = OverviewSource(overview)
        src.season_fields["se1"] = {"Overview": overview}
        b = MpvtkBrowser(app=None, source=src)
        b._pool = _SyncPool()
        b.controller = FakeController()
        b.server = "srv1"
        self.repaints = []
        real = b.invalidate
        b.invalidate = lambda *a, **kw: (self.repaints.append(1),
                                         real(*a, **kw))
        b.nav_stack = [dict(route)]
        b._load_route(b.route)
        return b

    def test_each_page_collapses_a_long_overview(self):
        for kind, route in PAGES:
            with self.subTest(kind):
                nodes, _h = build_scene(self.browser(route, LONG))
                self.assertIn("ov-more", ids(nodes))
                self.assertNotIn("The final act", texts(nodes))

    def test_zero_is_no_limit(self):
        for kind, route in PAGES:
            with self.subTest(kind), mock.patch.object(
                    settings, "overview_max_lines", 0):
                nodes, _h = build_scene(self.browser(route, LONG))
                self.assertNotIn("ov-more", ids(nodes))
                self.assertIn("The final act", texts(nodes))

    def test_the_setting_is_the_budget(self):
        """Fits in the default six, not in two."""
        text = "First paragraph.\n\nSecond.\n\nThird."
        route = PAGES[2][1]
        nodes, _h = build_scene(self.browser(route, text))
        self.assertNotIn("ov-more", ids(nodes))
        with mock.patch.object(settings, "overview_max_lines", 2):
            nodes, _h = build_scene(self.browser(route, text))
        self.assertIn("ov-more", ids(nodes))
        self.assertNotIn("Third", texts(nodes))

    def test_season_show_more_repaints_and_leaving_collapses(self):
        b = self.browser(PAGES[2][1], LONG)
        _n, h = build_scene(b)
        del self.repaints[:]
        h["ov-more"]["click"]()
        self.assertTrue(self.repaints, "Show more redrew nothing")
        nodes, _h = build_scene(b)
        self.assertIn("The final act", texts(nodes))
        b._page_for(b.route).close()
        nodes, _h = build_scene(b)
        self.assertNotIn("The final act", texts(nodes))


class OneDrawerTest(unittest.TestCase):
    def test_only_chrome_lays_an_overview_out(self):
        """A page calling overview_md.block itself skips the clamp, which
        is how the season page came to have none."""
        import pathlib
        root = pathlib.Path(md.__file__).parents[1]
        callers = sorted(
            p.relative_to(root).as_posix() for p in root.rglob("*.py")
            if "overview_md.block(" in p.read_text(encoding="utf-8"))
        self.assertEqual(["components/chrome.py"], callers)


if __name__ == "__main__":
    unittest.main()
