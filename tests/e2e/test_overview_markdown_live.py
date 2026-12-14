"""Markdown in an overview, as the server sends it (#863).

Four of the QA library's films carry markdown after the sentence that says
what they are for (stdjflib, `libraries.MARKDOWN_PLOTS`). The unit suite
parses strings this repository wrote; here the text has been through an NFO,
the server's database and its JSON, any of which may trim or reflow it, and
then through the shipped app's detail page and the cast screen.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _app  # noqa: E402
import _e2e  # noqa: E402
import _flows  # noqa: E402
from test_playback_lifecycle import _PlaybackCase  # noqa: E402

LOOSE = "Loose File Movie"
LONG_PARAGRAPH = "Movie With Provider Id"
STRAY_MARKS = ("A Movie With An Extremely Long Title That Goes On Well Past "
               "Any Reasonable Column Width And Keeps Going")


def film(session, name):
    """The film, skipping on a library built before the fixture."""
    item = session.find(name, library="Movies", fields="Overview")
    if "\n" not in (item.get("Overview") or ""):
        raise unittest.SkipTest(
            "%r has no markdown: rebuild the library (stdjflib) and start "
            "its server with --fresh" % name)
    return item


@_e2e.require_server
class WhatTheServerSendsTest(_e2e.ServerTestCase):
    """The parser over the server's own text, and the cast screen's data
    built the way the app builds it."""

    def blocks(self, item):
        from jellyfin_mpv_shim.mpvtk_browser.components import (
            chrome, overview_md)
        return [(b.kind, b.marker, b.lines)
                for b in overview_md.parse(chrome.overview(item))]

    def test_every_kind_of_block_survives_the_server(self):
        self.assertEqual(self.blocks(film(self.session, LOOSE))[1:], [
            ("heading", "", ["A Heading"]),
            ("para", "", ["Opening words, bold and italic,",
                          "then a line of their own."]),
            ("heading", "", ["What Is In It"]),
            ("item", "•", ["a first bullet"]),
            ("item", "•", ["a second, with code_in_it"]),
            ("item", "1.", ["one"]), ("item", "2.", ["two"]),
            ("quote", "", ["Somebody is quoted here."]),
            ("para", "", ["The last line of the loose overview."])])

    def test_marks_that_are_not_markup_are_left(self):
        self.assertEqual(self.blocks(film(self.session, STRAY_MARKS))[1:], [
            ("para", "", ["The code is ___."]),
            ("para", "", ["Critics gave it ***** and file_name_v2 of the "
                          "book, see [note](the appendix below)."]),
            ("para", "", ["This line was hard-wrapped by whatever tool "
                          "exported it."])])

    def test_cjk_and_right_to_left(self):
        found = [i for i in self.session.find_all(
            library="Movies", item_type="Movie", fields="Overview")
            if "日本語" in i["Name"]]
        self.assertEqual(1, len(found))
        self.assertEqual(self.blocks(film(self.session,
                                          found[0]["Name"]))[1:], [
            ("para", "", ["灯台守は、まだ出航していない船の帳簿を見つける。"]),
            ("item", "•", ["שומר המגדלור"]),
            ("item", "•", ["حارس المنارة"])])

    def test_the_cast_screen_is_given_plain_text(self):
        """The cast screen is one baked bitmap, so its words cannot be read
        off the window; this is the string it is baked from."""
        from jellyfin_mpv_shim.mpvtk_browser.cast import CastMixin
        item = film(self.session, LOOSE)
        whole = self.session.api.get_item(item["Id"])
        text = CastMixin._build_item_data(whole, _e2e.SERVER)["overview"]
        self.assertTrue(text.endswith(
            "A Heading\n\nOpening words, bold and italic,\n"
            "then a line of their own.\n\nWhat Is In It\n\n"
            "• a first bullet\n• a second, with code_in_it\n"
            "1. one\n2. two\n\nSomebody is quoted here.\n\n"
            "The last line of the loose overview."), text)


class TheDetailPageDrawsItTest(_PlaybackCase):
    """Show more and Show less, at the keyboard of the shipped app."""

    def drawn(self, frame):
        return " ".join(" ".join(
            n.get("text") or "" for n in frame.get("nodes", [])).split())

    def open(self, name):
        item = film(self.session, name)
        # The box takes keys one by one: a word is enough to find it.
        _flows.open_by_search(self.app, name.split(" ")[0] + " "
                              + name.split(" ")[1], item["Id"])
        return self.app.wait_for(
            lambda f: _app.node(f, "ov-more"), what="Show more")

    def toggle(self, label):
        # DOWN scrolls to it; TAB walks only what is already in view.
        self.app.move_to("ov-more", key="DOWN")
        return self.app.press_until(
            "ENTER", lambda f: label in self.drawn(f), what=label)

    def test_show_more_and_less(self):
        last = "The last line of the loose overview."
        first = self.drawn(self.open(LOOSE))
        self.assertIn("A movie sitting directly", first)
        self.assertNotIn(last, first)
        more = self.drawn(self.toggle("Show less"))
        for want in (last, "A Heading", "a first bullet", "bold and italic",
                     "Somebody is quoted here."):
            self.assertIn(want, more)
        for mark in ("# ", "**", "`", "<br>", "> "):
            self.assertNotIn(mark, more)
        self.assertNotIn(last, self.drawn(self.toggle("Show more")))

    def test_one_long_paragraph_collapses_too(self):
        self.assertNotIn("Sentence 40 of one long paragraph",
                         self.drawn(self.open(LONG_PARAGRAPH)))
        self.assertIn("Sentence 40 of one long paragraph",
                      self.drawn(self.toggle("Show less")))


if __name__ == "__main__":
    unittest.main()
