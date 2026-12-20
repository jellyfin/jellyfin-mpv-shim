"""Markdown in item overviews (#863): parsed, then drawn without the markup.

Input is :func:`chrome.overview`'s text -- HTML and BBCode already gone,
``<br>`` a newline, ``</p>`` a blank line. Headings, lists and quotes keep a
block layout; inline emphasis, links and code lose their delimiters and
are drawn plain. Inline bold/italic was spiked and backlogged
(.git/plan/2026-11-07-backlog-sweep/spike-863.md): it needs rich text in
the toolkit, and CJK bold and RTL do not survive it yet.

**Newlines** (owner, 2026-11-08): a lone newline is a line break, except
where the text is hard-wrapped -- a line that ends without sentence
punctuation, followed by one that starts lowercase, joins with a space.
That is jellyfin-web's rule (markdown's) for wrapped plots, and today's
for lists of names and "Starring:" lines. A blank line is a paragraph.

**There is no length cap, on purpose** (docs/do-not-fix.md section 3).
Overviews are server-supplied, and this runs on the scene-building path, so
every step here reads the text once: no pattern looks ahead for a closer and
nothing repeats until stable. tests/test_overview_md.py times each kind.
"""

import re
import unicodedata
from typing import Any, Dict, List, Optional, Tuple

from ...mpvtk.layout import LINE_H, wrap_text
from ...mpvtk.theme import Px, text_size
from ...mpvtk.widgets import Box, Column, Row, Text
from .. import theme

PARA, HEADING, ITEM, QUOTE, CODE = "para", "heading", "item", "quote", "code"

#: The closing #s are stripped in `_heading`: as an optional group here the
#: lazy text before them retried from every position of a run of spaces.
_ATX = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.*)$")
_SETEXT = re.compile(r"^ {0,3}(=+|-+)[ \t]*$")
_BULLET = re.compile(r"^ {0,3}[-*+][ \t]+(\S.*)$")
# Three digits, not CommonMark's nine: an overview that opens "1984. The
# year..." is a year, and a hanging "1984." marker column is what a nine-
# digit rule would draw.
_NUMBER = re.compile(r"^ {0,3}(\d{1,3})[.)][ \t]+(\S.*)$")
_QUOTE = re.compile(r"^ {0,3}>[ \t]?(.*)$")
_RULE = re.compile(r"^ {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$")
_FENCE = re.compile(r"^ {0,3}(```+|~~~+)(.*)$")
#: What ends a sentence or a label, so the next line is a new line, not more
#: of this one; and the quotes and brackets that may follow it.
_STOPS = ".!?:;\u2026\u3002\uff01\uff1f"
_CLOSERS = "'\"\u2019\u201d\u00bb)]"


class Block:
    __slots__ = ("kind", "lines", "level", "marker")

    def __init__(self, kind, lines, level=0, marker=""):
        self.kind = kind
        self.lines = lines       # plain text, one string per drawn line
        self.level = level       # heading level
        self.marker = marker     # "•" or "3."

    def __repr__(self):
        return "Block(%s, %r, %r)" % (self.kind, self.marker, self.lines)


def parse(text):
    """``text`` as blocks of plain lines, inline markup stripped."""
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    blocks: List[Block] = []
    para: List[str] = []
    fence: Optional[List[str]] = None
    mark = ""               # what opened it

    def flush():
        if para:
            blocks.append(Block(PARA, _join(para)))
            para.clear()

    for raw in text.split("\n"):
        if fence is not None:
            m = _FENCE.match(raw)
            # Its own kind, as long or longer, and nothing after it: "~~~"
            # in a ``` block is a line of it.
            if m and m.group(1).startswith(mark) and not m.group(2).strip():
                blocks.append(Block(CODE, fence))
                fence = None
            else:
                fence.append(raw.rstrip())
            continue
        m = _FENCE.match(raw)
        if m:
            flush()
            fence, mark = [], m.group(1)
            continue
        if not raw.strip():
            flush()
            continue
        m = _SETEXT.match(raw)
        if m and len(para) == 1:
            blocks.append(Block(HEADING, [para[0].strip()],
                                level=1 if m.group(1)[0] == "=" else 2))
            para.clear()
            continue
        if _RULE.match(raw):
            flush()
            continue
        m = _ATX.match(raw)
        if m:
            flush()
            blocks.append(Block(HEADING, [_heading(m.group(2))],
                                level=len(m.group(1))))
            continue
        m = _BULLET.match(raw)
        if m:
            flush()
            blocks.append(Block(ITEM, [m.group(1)], marker="\u2022"))
            continue
        m = _NUMBER.match(raw)
        # CommonMark: only a list starting at 1 may interrupt a paragraph,
        # so "...won in\n1994. The sequel..." stays prose.
        if m and (not para or m.group(1) == "1"):
            flush()
            blocks.append(Block(ITEM, [m.group(2)],
                                marker=m.group(1) + "."))
            continue
        m = _QUOTE.match(raw)
        if m:
            flush()             # a quote interrupts a paragraph (CommonMark)
            body = m.group(1)
            if blocks and blocks[-1].kind == QUOTE and body.strip():
                blocks[-1].lines.append(body)
            elif body.strip():
                blocks.append(Block(QUOTE, [body]))
            continue
        para.append(raw)
    if fence is not None:
        blocks.append(Block(CODE, fence))
    flush()
    for b in blocks:
        if b.kind != CODE:
            b.lines = [ln for ln in (_inline(x) for x in b.lines) if ln]
    return [b for b in blocks if b.lines]


def _heading(text):
    """An ATX heading's text without its closing #s, which count only when
    nothing or a space precedes them: "C#" keeps its #, "Title ##" does
    not."""
    text = text.rstrip(" \t")
    bare = text.rstrip("#")
    if not bare or bare[-1] in " \t":
        text = bare.rstrip(" \t")
    return text


def _join(lines):
    """A paragraph's raw lines as drawn lines, by the module's newline rule."""
    out: List[str] = []
    cur = [lines[0].strip()]        # parts of the line being built
    for prev, nxt in zip(lines, lines[1:]):
        nxt = nxt.strip()
        if prev.endswith(("\\", "  ")):          # a markdown hard break
            out.append(_unbreak(" ".join(cur)))
            cur = [nxt]
        elif nxt[:1].islower() and not _ends_sentence(prev):
            # A wrap. CJK has no case, so its lines never join -- and a
            # space there would be wrong anyway.
            cur.append(nxt)
        else:
            out.append(" ".join(cur))
            cur = [nxt]
    out.append(_unbreak(" ".join(cur)))
    return out


def _unbreak(line):
    """``line`` without a hard break's trailing backslash or spaces. Not a
    regex: ``(?:\\\\|  +)$`` searched a long run of spaces from each one
    in turn, quadratic in the run."""
    return (line[:-1] if line.endswith("\\") else line).rstrip()


def _ends_sentence(line):
    return line.rstrip().rstrip(_CLOSERS).endswith(tuple(_STOPS))


#: Everything that can be markup. Each alternative is a literal or one run
#: of one character class, so a failed match at a position costs O(1); the
#: autolink is the exception and stops at the next "<", so no character is
#: read by it twice.
_TOK = re.compile(
    r"\\[!\"#$%&'()*+,\-./:;<=>?@\[\\\]^_`{|}~]"
    r"|`+|\*+|_+|~+"
    r"|!?\[|\]|\(|\)"
    r"|<(?:https?|mailto):[^<>\s]+>")
_TICKS = re.compile(r"`+")
_WS = re.compile(r"\s")
_INK = re.compile(r"\S")
_QUOTES = re.compile(r"\\.|[\"']", re.S)      # with what is escaped passed over


def _inline(s):
    """One line without its inline markup."""
    toks = list(_TOK.finditer(s))
    if not toks:
        return s.strip()
    closes = _tick_closers(s) if "`" in s else {}
    parens = _paren_pairs(toks)
    links = _Destinations(s, parens)
    out = []            # str, or [char, count] for a delimiter run
    pos = skip = 0
    brackets = []       # index in `out` of each unclosed "[" or "!["
    openers: Dict[str, List[Any]] = {"*": [], "_": [], "~": []}

    for m in toks:
        a = m.start()
        if a < skip:
            continue
        out.append(s[pos:a])
        pos = m.end()
        t = m.group()
        c = t[0]
        if c == "\\":
            out.append(t[1])
        elif c == "`":
            # A run closes on the next run of its own length (CommonMark).
            close = closes.get(a)
            if close is None:
                out.append(t)
            else:
                out.append(s[pos:close[0]].strip())
                pos = skip = close[1]
        elif c == "<":
            out.append(t[1:-1])
        elif c in "![":
            brackets.append((len(out), pos))
            out.append(t)
        elif c == "]":
            if brackets:
                opened, text_at = brackets.pop()
                end = parens.get(pos)       # pos is the "(" after "]"
                # "[](u)" is left alone; an image may have no alt text.
                if end is not None and (a > text_at or s[text_at - 2] == "!") \
                        and links.at(pos + 1, end):
                    out[opened] = ""
                    pos = skip = end + 1
                    _drop_openers(openers, opened)
                    continue
            out.append(t)
        elif c in "()":
            out.append(t)
        else:
            _delimiter(s, a, pos, t, out, openers)
    out.append(s[pos:])
    return "".join(p if isinstance(p, str) else p[0] * p[1]
                   for p in out).strip()


def _delimiter(s, a, b, t, out, openers):
    """A run of ``*``, ``_`` or ``~``: close what it can of the openers
    before it, then wait as an opener itself. What is left of a run when
    the line ends is drawn."""
    c, n = t[0], len(t)
    run = [c, n]
    seq = len(out)
    out.append(run)
    stack = openers[c]
    unit = 2 if c == "~" else 1
    if n < unit:
        return
    can_open, can_close = _flanking(c, s[a - 1] if a else " ",
                                    s[b] if b < len(s) else " ")
    if can_close:
        while run[1] >= unit and stack:
            o_run, o_n, o_both, o_seq = stack[-1]
            # CommonMark's rule of three: "*a**b" is not emphasis. Stopping
            # here rather than looking further down keeps characters and
            # keeps this loop O(1) per run closed.
            if (c != "~" and (o_both or can_open) and (o_n + n) % 3 == 0
                    and (o_n % 3 or n % 3)):
                break
            use = min(run[1], o_run[1]) // unit * unit
            run[1] -= use
            o_run[1] -= use
            if o_run[1] < unit:
                stack.pop()
            # An opener inside the pair just made can no longer pair
            # outside it: "_a *b_ c*" keeps its asterisks (CommonMark).
            _drop_openers(openers, o_seq)
    if can_open and run[1] >= unit:
        stack.append((run, n, can_close, seq))


def _drop_openers(openers, seq):
    """Forget the delimiters waiting since ``seq`` in the output: what was
    just closed there is whole, and they are drawn."""
    for stack in openers.values():
        while stack and stack[-1][3] > seq:
            stack.pop()


class _Destinations:
    """Which parentheses after a "]" hold what a link goes to: one word or
    ``<any words>``, perhaps a title, and spaces round them (CommonMark).
    "[1](see the notes)" is prose.

    Links are asked about left to right, and one that is refused can hold
    the next. So whatever is looked for ahead is remembered: reading on from
    each would be quadratic in how deep they nest."""

    def __init__(self, s, parens):
        self.s, self.parens = s, parens
        self.space = self.angle = -1    # the next whitespace, the next ">"
        self.inks = {}                  # a run of spaces: where it ends
        #: an unescaped quote -> the next one of its kind, which ends a title
        self.quotes: Dict[int, int] = {}
        last: Dict[str, int] = {}
        for m in _QUOTES.finditer(s):
            q = m.group()
            if q[0] != "\\":
                if q in last:
                    self.quotes[last[q]] = m.start()
                last[q] = m.start()

    def _ink(self, at):
        if at not in self.inks:
            m = _INK.search(self.s, at)
            self.inks[at] = m.start() if m else len(self.s)
        return self.inks[at]

    def at(self, start, end):
        """``start`` is past the "(", ``end`` is its ")"."""
        s = self.s
        start = self._ink(start)
        if s[start] == "<":
            if self.angle < start:
                found = s.find(">", start)
                self.angle = found if found >= 0 else len(s)
            past = self.angle + 1
            if past > end:
                return False
            if past < end and not s[past].isspace():
                return False
        else:
            if self.space < start:
                m = _WS.search(s, start)
                self.space = m.start() if m else len(s)
            past = self.space
        if past >= end:
            return True
        title = self._ink(past)
        if title >= end:
            return True
        last = end - 1
        while s[last].isspace():
            last -= 1
        if title == last:
            return False
        return (self.parens if s[title] == "(" else self.quotes).get(
            title) == last


def _flanking(c, before, after):
    """(can open, can close) for a delimiter run between these two
    characters: CommonMark's flanking rule, as markdown-it's scanDelims."""
    b_space, a_space = before.isspace(), after.isspace()
    b_punct, a_punct = _punct(before), _punct(after)
    left = not a_space and (not a_punct or b_space or b_punct)
    right = not b_space and (not b_punct or a_space or a_punct)
    if c == "_":    # may not open or close inside a word
        return left and (not right or b_punct), right and (not left or a_punct)
    return left, right


def _punct(ch):
    return unicodedata.category(ch)[0] in "PS"


def _tick_closers(s):
    """{start of a backtick run: (start, end) of the next run as long}."""
    closes: Dict[int, Tuple[int, int]] = {}
    last: Dict[int, Tuple[int, int]] = {}
    for m in reversed(list(_TICKS.finditer(s))):
        n = m.end() - m.start()
        if n in last:
            closes[m.start()] = last[n]
        last[n] = (m.start(), m.end())
    return closes


def _paren_pairs(toks):
    """{index of a "(": index of the ")" that balances it}."""
    pairs, stack = {}, []
    for m in toks:
        t = m.group()
        if t == "(":
            stack.append(m.start())
        elif t == ")" and stack:
            pairs[stack.pop()] = m.start()
    return pairs


def _rtl(s):
    for ch in s:
        kind = unicodedata.bidirectional(ch)
        if kind in ("R", "AL"):
            return True
        if kind == "L":
            return False
    return False


def neutral(text):
    """Plain text for a consumer that draws a string (the cast screen): a
    blank line between blocks, one newline between lines in a block, list
    items tight with their marker in the line."""
    out: List[List[str]] = []       # the lines of each chunk
    prev_item = False
    for b in parse(text):
        lines = list(b.lines)
        if b.marker:
            lines[0] = "%s %s" % (b.marker, lines[0])
        if b.kind == ITEM and prev_item:
            out[-1].extend(lines)
        else:
            out.append(lines)
        prev_item = b.kind == ITEM
    return "\n\n".join("\n".join(chunk) for chunk in out)


_HEADING_SCALE = {1: 1.45, 2: 1.25}


def block(text, size, max_w, color=None, max_lines=None):
    """The overview as widgets: ``(node, truncated)``.

    Every node is a single-style ``Text``, so measurement is the toolkit's
    usual path. ``max_lines`` is a budget in body-text lines for the whole
    overview, a paragraph gap costing one; past it the rest is dropped and
    ``truncated`` is True.
    """
    color = color or theme.TEXT_FG
    size = text_size(size)
    budget = max_lines
    out: List[Column] = []
    cut = prev_item = False
    for b in parse(text):
        tight = b.kind == ITEM and prev_item
        if budget is not None and out and not tight:
            budget -= 1
        if budget is not None and budget <= 0:
            cut = True
            break
        node, used, short = _block_node(b, size, max_w, color, budget,
                                        first=not out)
        if node is None:        # not one of its lines fits what is left
            cut = True
            break
        if tight:
            out[-1].children.append(node)
        else:
            out.append(Column([node], gap=round(size * 0.3), w=max_w))
        prev_item = b.kind == ITEM
        if budget is not None:
            budget -= used
        if short:
            cut = True
            break
    return Column(out, gap=round(size * LINE_H), w=max_w), cut


def _block_node(b, size, max_w, color, budget, first):
    """One block's ``(node, body lines used, cut short)``. The node is None
    when not one of its lines fits ``budget``; the first block always gets
    one, so an overview is never drawn empty."""
    def text(s, sz, w, fg=color, bold=False):
        n = len(wrap_text(s, sz, bold, w))
        scale = sz / size
        keep = n if budget is None else min(n, int(budget / scale))
        if keep < 1:
            if not first:
                return None, 0, True
            keep = 1
        return (Text(s, size=sz, color=fg, bold=bold, wrap=True, w=w,
                     max_lines=keep if keep < n else None), keep * scale,
                keep < n)

    if b.kind == HEADING:
        # `size` is resolved, so the heading is scaled from it and stays
        # resolved: through text_size again the text factor applied twice.
        hs = Px(round(size * _HEADING_SCALE.get(b.level, 1.1)))
        return text(b.lines[0], hs, max_w, bold=True)
    if b.kind == ITEM:
        body = "\n".join(b.lines)
        if _rtl(body):
            # A hanging marker is a separate left-aligned node, which puts an
            # RTL item's bullet on the wrong side; inside the string, bidi
            # places it.
            return text("%s %s" % (b.marker, body), size, max_w)
        mw = round(size * (1.6 if b.marker == "\u2022" else 2.2))
        node, used, short = text(body, size, max_w - mw)
        if node is None:
            return None, 0, True
        return Row([Text(b.marker, size=size, color=theme.ACCENT, w=mw),
                    node], gap=0, align="start", w=max_w), used, short
    if b.kind == QUOTE:
        node, used, short = text("\n".join(b.lines), size, max_w - 16,
                                 fg=theme.SUBTLE_FG)
        if node is None:
            return None, 0, True
        return Row([Box(w=3, bg=theme.SUBTLE_FG), node], gap=13,
                   align="stretch", w=max_w), used, short
    return text("\n".join(b.lines), size, max_w)
