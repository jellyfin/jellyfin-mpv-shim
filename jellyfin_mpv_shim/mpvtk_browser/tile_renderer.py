"""``TileRenderer`` -- artwork plumbing and tile/row/grid construction.

A component by ``docs/archive/ARCHITECTURE_TARGET.md`` §1.4's test: it needs
render resources and callbacks, never ``nav``, ``source`` or ``route``. What it
takes instead:

``art``
    Render resources: the strip store, the thumbnail store, and the three tile
    geometries. Held live rather than snapshotted, because the browser swaps
    its stores when mpv is re-created.
``scroll``
    A :class:`~.scroll_state.ScrollState`. Virtualized rows are windowed
    against it, which is why it and ``art`` had to be extracted together --
    apart means threading a callback between two half-built objects.

Plus three callbacks for what only the shell can answer: what a tile click
should do, whether keyboard navigation is engaged (carousel arrows hide under
the mouse), and the live app handle (page-scroll buttons drive the renderer
directly). The downloaded-id sets live here because the badge is the only
thing that reads them.

What deliberately did NOT move is the tile context menu: it needs ``route``,
``navigate``, ``run_async`` and the gateway, so it is page work rather than
rendering. Shapes, plating and decorations are in docs/artwork-pipeline.md.
"""

import dataclasses
import logging
from collections import Counter
import time

from ..extras import is_extra
from ..i18n import _
from ..mpvtk.scaling import px, raster
from ..mpvtk.widgets import (
    Box,
    Button,
    Column,
    HScroll,
    Icon,
    Image,
    ImageMap,
    Row,
    Spacer,
    Stack,
    Table,
    Text,
    virtual_window,
)
from . import components, theme
from .components import chrome
from .components.detail import fmt_ticks
from .strips import Tile, logo_plate
from .thumbnails import make_key

log = logging.getLogger("mpvtk_browser.tile_renderer")

#: Gap between grid cells.
GRID_GAP = 12
#: Width of a carousel's page arrow.
ARROW_W = 38
#: Height of one row in a track table.
TRACK_ROW_H = 34

#: Padding around a focus ring, so it is not clipped by its container.
RING_PAD = 5

#: A carousel's strip is full width and pads itself, so this is the inset
#: from the WINDOW edge at which the first tile's artwork sits -- which has
#: to be the page margin, because that is what everything else on the page
#: lines up on. The ring allowance is not added to it: the ring is meant to
#: hang outside the margin, and adding it here would push the artwork 5px
#: right of every heading and paragraph on the screen.
ROW_LEAD = chrome.CONTENT_PAD

#: Gap between a section title and the strip it titles, on top of the 2px the
#: heading Box and the RING_PAD the strip already spend -- so the visible
#: distance is this plus 7.
#:
#: Deliberately much smaller than the gap *between* sections, which is what
#: makes a title read as belonging to the row under it. At 10 the two were
#: 17 and 27, near enough to equal that every heading floated between two
#: strips instead of heading one, and the page read as evenly spaced bands.
#: jellyfin-web puts the whole gap between sections and none inside one:
#: `.sectionTitleContainer-cards` is `margin: 0; padding-top: 1.25em`, so its
#: scroller follows the title immediately.
TITLE_GAP = 2

#: Inset for the round page arrow (see _arrow_bitmap). Wider than RING_PAD so
#: the circle sits clear of the window edge.
ARROW_INSET = 8

#: Fallback arrow fill, for the (test-only) case of drawing before a theme has
#: been applied. Themes carry their own; see themes.DEFAULT["arrow_bg"].
ARROW_BG = "202020"
ARROW_ALPHA = 180

#: Opacity multiplier for a page button that has run out of row to page.
ARROW_DISABLED_ALPHA = 0.35

#: How long a page button takes to ease the row to its new offset (ms).
#: Long enough to read as movement and show which way the row went. It is
#: deliberately longer than the renderer's hold-repeat interval: a held button
#: re-aims mid-slide, and because the renderer reports the *destination* of a
#: slide rather than its current position, each repeat pages a clean whole
#: page and the row simply keeps gliding.
PAGE_SLIDE_MS = 180

#: Slack when comparing an offset against an end stop. The renderer clamps to
#: its own physical max and hands the value back through a logical round-trip,
#: so "at the end" is never exactly equal.
_EDGE_EPS = 1.0


#: Canonical aspect ratios a measured median is rounded onto, with the
#: tolerance jellyfin-web uses for each (``imageLoader.js:209-233``). Order
#: matters -- the first match wins, and the bands overlap.
#:
#: This is not cosmetic. The buckets are decided *after* snapping, so a
#: library whose median lands at 1.19 -- inside 4:3's band and outside
#: square's -- is landscape in web and would be square without this step.
#: Real libraries sit near these numbers rather than on them, which is the
#: whole reason web rounds.
_SNAP_RATIOS = (
    (2 / 3, 0.15),      # poster
    (16 / 9, 0.2),      # still / backdrop
    (1.0, 0.15),        # square
    (4 / 3, 0.15),      # 4:3 video
)


def _snap_ratio(value):
    """Round a measured median onto the nearest canonical ratio, or leave it
    alone. jellyfin-web's ``getPrimaryImageAspectRatio`` tail."""
    for target, tolerance in _SNAP_RATIOS:
        if abs(target - value) <= tolerance:
            return target
    return value


def page_geometry(view, count, geom):
    """``(pitch, per_page, max_offset)`` for a carousel of ``count`` tiles of
    ``geom`` laid out in a ``view``-wide viewport. All logical px.

    ``pitch`` is tile-to-tile distance. ``per_page`` is how many tiles are
    *fully* visible at an item-aligned offset — the paging step. ``max_offset``
    is the offset at which the last tile sits flush against the right edge.

    The offset convention is the one :meth:`TileRenderer.hscroll_row` sets up:
    the strip is inset by ``ROW_LEAD``, so an offset of ``k * pitch`` puts
    tile ``k`` on the page margin rather than against the window edge.
    Aligning to ``ROW_LEAD + k * pitch`` instead would double the inset and
    leave the row hanging a margin short of where it was asked to go.
    """
    pitch = geom.tile_w + geom.gap
    # Tile k is fully visible at offset j*pitch while
    # ROW_LEAD + (k - j) * pitch + tile_w <= view.
    per = max(1, int((view - ROW_LEAD - geom.tile_w) // pitch) + 1)
    total = 2 * ROW_LEAD + count * pitch - geom.gap
    return pitch, per, max(0.0, total - view)


def page_target(offset, direction, view, count, geom):
    """Where a page button should scroll to, or ``None`` if the row is already
    against that end (which is also what disables the button).

    This is jellyfin-web's ``scrollerItemSlideIntoView`` behaviour: a page
    advances by whole tiles, and a tile left half-cut at the trailing edge
    becomes the leading tile of the next page rather than being skipped. Ported
    by behaviour, not line by line — jf-web's index arithmetic assumes a bare
    grid with no gap and no leading pad, and carries a compensating ``-1`` that
    does not survive the translation.
    """
    pitch, per, max_offset = page_geometry(view, count, geom)
    if direction < 0 and offset <= _EDGE_EPS:
        return None
    if direction > 0 and offset >= max_offset - _EDGE_EPS:
        return None
    # The leading tile: the leftmost one at least partially in view. Paging
    # forward from it by a full page therefore lands on the first tile that
    # was NOT fully visible — the half-cut one at the trailing edge.
    leading = int((offset + _EDGE_EPS) // pitch)
    target = (leading + direction * per) * pitch
    return min(max(0.0, float(target)), max_offset)


#: Diameter of the hover play chip, as a fraction of the tile's SHORT side,
#: and the bounds it is clamped to. Proportional because the tiles it lands
#: on run from a 90px banner strip to a 225px poster, and a fixed size is
#: either lost on one or covering the artwork on the other.
CHIP_FRACTION = 0.34
CHIP_MIN = 28
CHIP_MAX = 56

#: How much the chip grows when the pointer is on the chip ITSELF rather than
#: just on the tile. The tile-level state says "there is something to press
#: here"; this one says "you are on it", which is the answer every other
#: control in the app gives -- a HUD button takes an accent wash on hover and
#: this is the same gesture, baked into a bitmap because it has to composite
#: over artwork (see _play_chip_bitmap).
CHIP_HOT_SCALE = 1.18

#: Opacity of the accent wash behind the lit chip, 0-255. The number the HUD
#: buttons use (widgets.Button's flat mode -> renderer draw_rect a=70): a
#: translucent accent disc under a solid accent glyph. Copied rather than
#: approximated so the two controls answer the pointer identically.
CHIP_HOT_ALPHA = 70


def _flat_image(box, colour):
    """A solid ``colour`` panel at physical ``box``, as a PIL image.

    Only for the banner's waiting state, which is composed through the same
    ``compose_banner`` as the real thing so the heading lands in the same
    place. Made at full size rather than 1x1-and-scaled because
    ``scale_to_cover`` would resample it, and a resample of one pixel is
    both wasteful and (with some filters) not the colour asked for.
    """
    from PIL import Image as PILImage

    return PILImage.new("RGBA", (max(1, box[0]), max(1, box[1])),
                        theme.rgb(colour, 255))


def _play_chip_bitmap(size, hot=False):
    """The round play button that appears on a hovered tile, at physical size.

    A BITMAP for the same reason the carousel arrows are one: mpv composites
    overlay bitmaps above all script ASS, so anything drawn as a node would
    be *under* the poster strip it is meant to sit on (GUIDE §6). Same
    supersample-and-shrink, which is what makes the circle read as round
    rather than as a notch cut out of the artwork.

    ``hot`` is the pointer being on the chip: the HUD button's hover, which
    is a translucent accent wash under a solid accent glyph. The renderer
    cannot do this for us -- it restyles nodes, and a bitmap has no style to
    change -- so the state is baked into a second bitmap and cached under its
    own key.
    """
    from PIL import Image as PILImage, ImageDraw

    active = theme.active() or {}
    w = px(size)
    ss = 3
    big_w = w * ss
    big = PILImage.new("RGBA", (big_w, big_w), (0, 0, 0, 0))
    d = ImageDraw.Draw(big)
    fill = (theme.rgb(theme.ACCENT, CHIP_HOT_ALPHA) if hot
            else theme.rgb(active.get("arrow_bg", ARROW_BG),
                           int(active.get("arrow_alpha", ARROW_ALPHA))))
    d.ellipse([0, 0, big_w - 1, big_w - 1], fill=fill)
    # A filled triangle, nudged right of centre: a play glyph centred on its
    # bounding box reads as sitting left of centre in a circle.
    c = big_w / 2.0
    r = big_w * 0.22
    d.polygon([(c - r * 0.75 + r * 0.25, c - r),
               (c - r * 0.75 + r * 0.25, c + r),
               (c + r * 0.95, c)],
              # Solid accent on the wash, which is the HUD's icon tint --
              # the glyph is what has to read, and the disc behind it is
              # only there to say the pointer is on a control.
              fill=theme.rgb(theme.ACCENT if hot else theme.TEXT_FG, 255))
    lanczos = PILImage.LANCZOS  # type: ignore[attr-defined]
    return big.resize((w, w), lanczos)


def _arrow_bitmap(direction, disabled=False):
    """A round, translucent carousel page button as a PIL bitmap at physical
    size, for the ``overlay`` arrow mode.

    Drawn as a BITMAP (not an ASS box) so it composites above the poster strip
    and alpha-blends — its transparent corners show the artwork underneath,
    with no occlusion rect whose corners would reveal the dark window
    background. Supersampled and downscaled: the circle's antialiased edge is
    what sells it as round rather than as a notch cut out of the strip.

    ``disabled`` fades the whole button rather than dropping it, so the row's
    controls do not jump around as it reaches an end. It has to be baked in:
    the renderer has no disabled state, and could not restyle a bitmap anyway.
    """
    from PIL import Image as PILImage, ImageDraw

    active = theme.active() or {}
    fade = ARROW_DISABLED_ALPHA if disabled else 1.0
    w = px(ARROW_W)
    ss = 3  # supersample then downscale for smooth, anti-aliased edges
    big_w = w * ss
    big = PILImage.new("RGBA", (big_w, big_w), (0, 0, 0, 0))
    d = ImageDraw.Draw(big)
    d.ellipse([0, 0, big_w - 1, big_w - 1],
              fill=theme.rgb(active.get("arrow_bg", ARROW_BG),
                             int(active.get("arrow_alpha", ARROW_ALPHA)
                                 * fade)))
    s = big_w * 0.20
    c = big_w / 2.0
    lw = max(2, int(round(big_w * 0.09)))
    base = c + s * 0.5 if direction < 0 else c - s * 0.5
    tip = c - s * 0.5 if direction < 0 else c + s * 0.5
    d.line([(base, c - s), (tip, c), (base, c + s)],
           fill=theme.rgb(theme.TEXT_FG, int(255 * fade)), width=lw,
           joint="curve")
    lanczos = PILImage.LANCZOS  # type: ignore[attr-defined]
    return big.resize((w, w), lanczos)


class TileRenderer:
    """Builds tiles, rows and grids. Owns the decoded-poster cache."""

    # A thumbnail fetch that fails transiently is retried on a later repaint,
    # but not immediately: a server that is down or slow would otherwise get a
    # fresh burst on every scroll frame. Attempts are capped so a permanently
    # broken URL settles instead of retrying for the life of the session.
    IMG_RETRY_BACKOFF = 5.0    # seconds, doubled per attempt
    IMG_MAX_ATTEMPTS = 4

    # A banner is a wide crop, not a 16:9 frame — two-thirds the height of
    # the equivalent 16:9 box, which is roughly 2.4:1.
    BANNER_RATIO = 9 / 16 * 2 / 3

    def __init__(self, art, scroll,
                 on_open=None, nav_mode=None, get_app=None,
                 on_play=None, can_play=None):
        #: Live resource provider. Read through rather than snapshotted:
        #: `source` and `server` are swapped by set_source at arbitrary
        #: moments (a reconnect, a user switch) and the stores are replaced
        #: when mpv is re-created, so a captured copy goes stale.
        self.art = art
        self.scroll = scroll
        #: What a tile click does. Takes the item dict.
        self.on_open = on_open or (lambda _item: None)
        #: True while keyboard/remote navigation is driving, which hides the
        #: carousel's mouse-only arrows.
        self.nav_mode = nav_mode or (lambda: False)
        #: The live MpvtkApp, for the page-scroll buttons.
        self.get_app = get_app or (lambda: None)
        #: What the hover play chip does, and which items get one. Separate
        #: from ``on_open``: a tile click opens the page, the chip starts
        #: playback -- and for a container those are genuinely different
        #: (see MpvtkBrowser._play_tile).
        self.on_play = on_play
        self.can_play = can_play or (lambda _item: False)
        #: Which tile the pointer is on, and which NODE it is actually on --
        #: the tile or the chip drawn inside it. The second is what a leave
        #: event is matched against; the first is what gets a chip. Set from
        #: the renderer's enter/leave events (see set_hover).
        self._hover = None
        self._hover_node = None

        # Dedup/backoff bookkeeping around fetching decoded images. Private:
        # nothing outside tile rendering reads these.
        #
        # The images themselves live in ThumbnailStore's LRU and nowhere else.
        # There used to be a `_posters` dict here as well, and it was the real
        # owner: every decoded poster and detail-page banner the browser had
        # ever drawn stayed in it for the life of the process, so the 96 MiB
        # budget, the LRU's eviction and the per-navigation trim_memory() were
        # all releasing a reference that was not the last one. Two owners and
        # one of them unbounded is the same as no budget at all.
        self._requested = set()
        self._img_retry = {}

        # Downloaded ids behind the tile badge. Replaced wholesale by
        # set_downloaded rather than mutated, so a reader never sees a
        # half-updated set.
        self._downloaded = set()
        self._downloaded_series = set()
        self._downloaded_seasons = set()
        self._downloaded_playlists = set()

    #: Suffix marking the chip's own node. The chip sits INSIDE the tile it
    #: belongs to, so the pointer moving onto it is the pointer leaving the
    #: tile as far as the renderer is concerned; both ids resolve back to the
    #: same tile here, or the chip would take itself away on contact.
    CHIP_SUFFIX = "-play"

    def set_hover(self, node_id):
        """Pointer entered a tile, or the chip drawn on one. Repaints if the
        TILE changed -- moving from a tile onto its own chip is still the
        same tile, and repainting there would take the chip away under the
        pointer that had just reached it. The chip's own appearance does
        change on arrival -- it lights up, like every other control -- so the
        repaint happens for either."""
        was_node, was_tile = self._hover_node, self._hover
        self._hover_node = node_id
        self._hover = self._tile_of(node_id)
        if (was_node, was_tile) == (self._hover_node, self._hover):
            return
        invalidate = getattr(self.art, "invalidate", None)
        if invalidate is not None:
            invalidate()

    def end_hover(self, node_id):
        """Pointer left ``node_id``. Ignored unless that is still where the
        pointer was last known to be: the renderer reports the arrival before
        the departure (see update_slider_hover), so a leave for something
        already moved on from describes a state that is over -- and taking it
        at face value would blank the chip that had just been asked for."""
        if node_id == self._hover_node:
            self.set_hover(None)

    def _tile_of(self, node_id):
        """The tile a hovered node belongs to. The chip is its own node
        inside the tile it is drawn on, so both answer the same tile."""
        if node_id and node_id.endswith(self.CHIP_SUFFIX):
            return node_id[:-len(self.CHIP_SUFFIX)]
        return node_id

    def set_downloaded(self, items, series, seasons, playlists):
        """Install fresh downloaded-id sets (from the sync catalog)."""
        self._downloaded = items
        self._downloaded_series = series
        self._downloaded_seasons = seasons
        self._downloaded_playlists = playlists

    def body_w(self, w):
        return chrome.body_width(w, chrome.CONTENT_PAD)

    #: Item types whose artwork is square, not a 2:3 poster: music, and
    #: playlists (whose own Primary image is a square). Rendering them in a
    #: poster frame pillarboxes the art.
    SQUARE_TYPES = {"Playlist", "MusicAlbum", "MusicArtist", "Audio",
                    "MusicGenre"}

    #: Aspect-ratio thresholds jellyfin-web's ``cardBuilder.setCardData``
    #: uses to pick a row's shape. Its ``>= 3`` banner case is folded into
    #: landscape: a banner is a shape this browser does not have, and a 3:1
    #: image in a 16:9 frame is a far smaller lie than one in a 2:3 frame.
    LANDSCAPE_RATIO = 1.33
    SQUARE_RATIO = 0.8

    def auto_geom(self, items, default=None, default_type="Primary"):
        """``(geom, image_type)`` for a row, chosen the way jellyfin-web does.

        Its card builder resolves a shape from the **median**
        ``PrimaryImageAspectRatio`` across the row and applies it to every
        card — so a Live TV row whose programmes carry 2:3 posters renders
        as posters, and one carrying 16:9 stills renders as landscape. That
        is why the same screen shows both, and it is a *per row* decision,
        which is exactly what a strip can reproduce (one strip is composited
        at one tile size).

        The median, not the mean: one oddly-shaped entry in a row of twenty
        must not reshape the row.

        ``image_type`` follows the same rule jellyfin-web's ``preferThumb:
        'auto'`` does — thumbs only where the row came out landscape.
        Items with no ratio at all fall back to ``default``.
        """
        ratios = sorted(r for r in (i.get("PrimaryImageAspectRatio")
                                    for i in items or () if i)
                        if isinstance(r, (int, float)) and r > 0)
        if not ratios:
            return (self.caption_geom(items, default or self.art.geom),
                    default_type)
        middle = len(ratios) // 2
        median = (ratios[middle] if len(ratios) % 2
                  else (ratios[middle - 1] + ratios[middle]) / 2.0)
        median = _snap_ratio(median)
        if median >= self.LANDSCAPE_RATIO:
            # Through caption_geom like the other two exits. This one went
            # bare, which made THIRD_LINE_MAX_W unreachable for exactly the
            # geometry its own docstring justifies itself with -- "at Extra
            # Compact a landscape tile is 180 and genuinely does not fit" --
            # so a Live TV row at that cover size ellipsized the air time
            # away again, which is the regression the third line exists to
            # fix.
            return (self.caption_geom(items, self.art.geom_wide), "Thumb")
        if median > self.SQUARE_RATIO:
            return self.caption_geom(items, self.art.geom_square), "Primary"
        return self.caption_geom(items, self.art.geom), "Primary"

    #: Widest tile that gets a listing's air time on its own line. The
    #: landscape tile is 240 logical px and holds "BBC Two   ·   20:00 -
    #: 20:30" comfortably; the poster is 150 and the square 170, and neither
    #: does -- the channel name eats the line and the time, which is the
    #: half a listing exists to tell you, is ellipsized off the end.
    #:
    #: A width rather than "is this the poster geometry", because Cover Size
    #: and a theme both move these: at Extra Large a poster is 255 wide and
    #: genuinely does fit the joined line, and at Extra Compact a landscape
    #: tile is 180 and genuinely does not.
    THIRD_LINE_MAX_W = 200

    #: Smallest art cell that gets a placeholder glyph. Below it the icon is
    #: noise in a dense list; above it a bare rectangle reads as broken.
    GLYPH_MIN = 64

    def caption_geom(self, items, geom):
        """``geom``, resized to the caption lines these items actually use.

        Idempotent and cheap, so it can be asked wherever a geometry meets a
        list of items. It has to be asked by whoever *keeps* the geometry,
        though, not deep inside the compositor: a grid computes its row
        pitch, its scroll snap and its virtualization window from
        ``strip_h``, so a band that grew after those were taken windows the
        wrong rows and snaps to the wrong stops.
        """
        if components.has_no_subtitles(items):
            # A library, genre or person card: the band under it was sized
            # for a second line that this row's items cannot produce, and
            # the hover ring drew around the empty half of it.
            return geom.single_line()
        if geom.tile_w > self.THIRD_LINE_MAX_W:
            return geom
        for item in items or ():
            if item and components.air_time_line(item):
                return geom.with_caption_lines(3)
        return geom

    def square_geom(self, items):
        """``geom_square`` when every item's art is square, else None.

        A strip is composited at one tile size, so this is a per-grid
        decision, not per-tile — hence "every item".

        Was ``ViewsMixin._square_geom``; it is a question about artwork
        geometry, and the geometries live here.
        """
        types = {i.get("Type") for i in items or ()}
        if types and types <= self.SQUARE_TYPES:
            return self.art.geom_square
        return None

    def _request_image(self, key, url, box, cover=False):
        """Return a cached decoded PIL image for ``key`` (poster/backdrop/…),
        or None while it loads — requesting it once from the thumbnail pool.
        The next repaint (woken by the pool's notify) picks it up.

        ``cover`` says the box will be FILLED rather than fitted, so the
        decode crops to its shape instead of contain-ing inside it. Only the
        one pairing ``_contains`` covers passes it; see there and
        ``thumbnails._fit_into``.

        Read *through* the store's cache rather than keeping a copy: it is the
        thing the memory budget is enforced on, and a second dict here made
        that budget decorative. An eviction therefore costs a re-request —
        which is the trade the budget exists to make, and lands on the disk
        cache rather than the server."""
        if self.art.thumbs is None or not url:
            return None
        img = self.art.thumbs.get_cached(key)
        if img is not None:
            return img
        if key in self._requested:
            return None
        retry_at = self._img_retry.get(key)
        if retry_at is not None and time.time() < retry_at[1]:
            return None            # cooling off after a failed attempt
        self._requested.add(key)
        self.art.thumbs.request(key, url, box,
                                lambda im, k=key: self._image_done(k, im),
                                cover=cover)
        return None

    def _image_done(self, key, image):
        """Thumbnail delivery, on the loop thread.

        ``image`` is None when the fetch failed. Releasing the dedup marker
        is the whole point: it used to be set before dispatch and never
        cleared, so one timed-out poster stayed blank for the rest of the
        process — no navigation, scroll or re-open would ask again. A
        permanent miss (the server says there's no such image) keeps the
        marker, so it isn't asked for again either."""
        if image is not None:
            # The store has already put it in its LRU; releasing the dedup
            # marker is what lets an evicted image be asked for again. Keeping
            # it (as the old `_posters` dict allowed) would make the first
            # eviction of a key permanent — a blank tile no navigation could
            # repair. Re-entry is still impossible while the image is cached:
            # _request_image finds it before it looks here.
            self._requested.discard(key)
            self._img_retry.pop(key, None)
            return
        if self.art.thumbs is not None and self.art.thumbs.is_gone(key):
            return                 # no such image; stop asking
        attempts = self._img_retry.get(key, (0, 0.0))[0] + 1
        if attempts > self.IMG_MAX_ATTEMPTS:
            return                 # give up, keeping the marker set
        self._img_retry[key] = (
            attempts,
            time.time() + self.IMG_RETRY_BACKOFF * (2 ** (attempts - 1)))
        self._requested.discard(key)
    @classmethod
    def _contains(cls, resolved, geom, item=None):
        """Whether this artwork must be drawn WHOLE rather than filling the
        tile. **Contain is the default; one pairing covers.**

        The one is a POSTER GOING INTO A POSTER TILE, where a crop costs a few
        percent off 2:3 key art and buys a perfectly uniform grid. Everywhere
        else the tile and the artwork can disagree by a lot -- a Home Videos
        library, one film in a row of episodes, a wordmark with no frame it
        was cut for -- and a crop is destructive in proportion.

        The per-row shape decision cannot fix that, because the mismatch is
        per ITEM; this is the half that can. Nearly free where it changes
        nothing: agreeing artwork gives the same picture either way.
        See docs/artwork-pipeline.md section 3.
        """
        if geom is None:
            return True                      # unknown shape: the safe answer
        if resolved != "Primary":
            return True                      # Thumb, Backdrop, Logo, Banner…
        if not cls._poster_shaped(geom.tile_w / float(geom.tile_h or 1)):
            return True
        return not cls._poster_shaped(cls._item_ratio(item))

    @classmethod
    def _poster_shaped(cls, ratio):
        """Taller than square, or unmeasurable.

        Unmeasurable counts as a poster ON PURPOSE, and only ever reaches
        here about artwork already going into a poster tile: most library
        items carry no ``PrimaryImageAspectRatio`` at all, and treating that
        as "not a poster" would letterbox every ordinary film grid on the
        strength of a missing field.
        """
        return ratio is None or ratio <= cls.SQUARE_RATIO

    @staticmethod
    def _item_ratio(item):
        ratio = (item or {}).get("PrimaryImageAspectRatio")
        if isinstance(ratio, (int, float)) and ratio > 0:
            return float(ratio)
        return None

    def poster_for(self, item, geom, image_type="Primary", inherit=True):
        """Return (PIL image or None, cache tag, contain). Requests the
        poster once if absent; the strip recomposites when it arrives (tag
        changes). ``contain`` says the artwork must be drawn whole rather
        than filling the tile -- see :meth:`_contains`.

        ``inherit`` is passed straight to ``image_spec`` — see there. It is
        not part of the cache key because it does not need to be: the key is
        built from the spec the chain *resolved to*, so two rows asking about
        the same item with different inherit settings land on different keys
        whenever they resolve to different images, and share one when they
        do not."""
        # Art is fetched at physical size: the renderer crops rather than
        # resamples, so a 1x poster under a 2x UI would render as a corner
        # fragment. Jellyfin resizes server-side, so this costs nothing but
        # bandwidth.
        w, h = raster(geom.tile_w, geom.tile_h)
        if "_image_url" in item:
            # A pseudo-item (a chapter) carrying its own spec+url: chapter
            # art is indexed, so it isn't addressable through image_spec.
            spec, url = item.get("_image_spec"), item.get("_image_url")
            if not spec or not url:
                return None, "", True
            key = make_key(spec[0], spec[1], spec[2], w, h)
            # Contained, like everything that is not a poster. The chapter
            # tile is shaped from the video's own aspect, but only from two
            # choices -- a 4:3 source lands in the 16:9 tile, and a crop
            # there takes the sides off a frame of the film.
            return self._request_image(key, url, (w, h)), key, True
        spec = self.art.source.image_spec(item, image_type, w, inherit=inherit)
        if not spec or self.art.server is None:
            return None, "", True
        item_id, itype, itag = spec
        contain = self._contains(itype, geom, item)
        # In the key as well as in the request: fill and fit are two different
        # pictures of one source at one size, and the store caches them to
        # disk.
        key = make_key(item_id, itype, itag, w, h,
                       fit="fit" if contain else "")
        url = self.art.source.image_url(self.art.server, item_id, itype, itag,
                                        w, h, fill=not contain)
        # `cover` where the tile covers: the paint-time crop
        # (strips._paint_poster) is what the artwork is finally shaped by,
        # and a contain-ing decode in front of it discards the pixels that
        # crop needs -- see thumbnails._fit_into for what that cost.
        return (self._request_image(key, url, (w, h), cover=not contain),
                key, contain)

    def art_cell(self, item, size=28):
        """Small square album-art bitmap for a table cell (track lists);
        a placeholder box while it loads or when the item has none.
        Each cell is its own overlay, so only use in virtualized or
        short tables (the 63-overlay budget is shared)."""
        ps = px(size)
        spec = self.art.source.image_spec(item, "Primary", ps)
        if spec and self.art.server is not None:
            item_id, itype, itag = spec
            key = make_key(item_id, itype, itag, ps, ps)
            # maxWidth, not fill. The server COVERS rather than crops
            # (measured), and `_load_image` contains the result back into
            # this same square box -- so both routes land on exactly the
            # same picture, and fill differs only by forcing a server-side
            # resize and sending the covering frame: a 400x100 channel logo
            # comes back 136x34 instead of 34x8.
            url = self.art.source.image_url(self.art.server, item_id, itype,
                                        itag, ps, fill=False)
            img = self._request_image(key, url, (ps, ps))
            if img is not None:
                # Derived here rather than asked of the caller: the guide's
                # channel column and a track list both reach this, and a flag
                # every call site has to remember is one some call site will
                # not.
                from . import live_tv

                live = live_tv.is_channel_artwork(item)
                img = self._plated(img, live)
                # The plate is baked into the cached bitmap, and `key` is
                # keyed on the RESOLVED ARTWORK rather than on the item --
                # a Timer and its TvChannel produce the identical spec, and
                # get opposite answers here. Nothing routes both through an
                # art cell today; keeping them apart costs one character and
                # means nothing has to.
                key = key + ":l" if live else key
                # No lsize: this is decoded artwork, not a canvas we sized.
                # The server preserves aspect, so a "square" request comes
                # back e.g. 56x52 and the logical footprint is whatever the
                # bitmap actually is. What must be scaled here is the
                # *request* above, not the result.
                b = self.art.strips.bitmap(key, img)
                return Image(b["src"], b["iw"], b["ih"], v=b.get("v", 0),
                             w=b["lw"], h=b["lh"])
        return self._art_placeholder(size, item)
    @staticmethod
    def _plated(img, live=False):
        """``img``, given the backing transparent artwork should sit on.

        An art cell is its own overlay with nothing drawn behind it, so a
        transparent logo composites straight onto ``WINDOW_BG`` — which is
        where the guide's channel column draws every logo it has. A tile gets
        the same treatment by recolouring its card (see
        ``StripStore._paint_poster``); this is the no-card version of it.

        Which backing that is comes from ``strips.logo_plate``, so this and
        the tile compositor answer #637's settings the same way. ``live``
        picks which of the two applies — see ``live_tv.is_channel_artwork``.
        """
        from ..imageutil import flatten_onto, with_shadow

        plate = logo_plate(img, live)
        if plate is None:
            return img
        if plate.shadow:
            img = with_shadow(img)
        # Same corner radius _art_placeholder uses, so a plated logo and the
        # box standing in for a missing one are the same shape.
        return flatten_onto(img, plate.color, radius=px(4))

    @staticmethod
    def _art_placeholder(size=28, item=None):
        """Same-sized stand-in for an art cell — while it loads, when the
        item has none, and for rows outside the virtual window (which must
        not composite: see _track_list).

        ``item`` earns the cell the same glyph a *tile* with no artwork
        gets. Without it an album or artist header was a blank rounded
        rectangle sitting directly above a row of tiles that all carried
        the person icon: one missing-image condition, two renderings, side
        by side.

        Only above ``GLYPH_MIN``. A track table's 28px cell is too small
        for an icon to be anything but noise, and it is a cell in a list
        that already names what it is."""
        kids = []
        if item is not None and size >= TileRenderer.GLYPH_MIN:
            glyph = components.placeholder_glyph(item)
            # placeholder_glyph answers an icon NAME or a single initial,
            # and the two are told apart by looking the name up -- the same
            # test strips._paint_poster makes. A letter goes through Text.
            kids = [Icon(glyph, size // 3, color=theme.SUBTLE_FG)
                    if len(glyph) > 1
                    else Text(glyph, size=max(14, size // 3),
                              bold=True, color=theme.SUBTLE_FG)]
        return Box(kids, w=size, h=size, bg=theme.PLACEHOLDER_BG, radius=4,
                   align="center", direction="row", justify="center")
    def is_downloaded(self, item):
        iid, t = item.get("Id"), item.get("Type")
        if iid in self._downloaded:
            return True
        if t == "Series":
            return iid in self._downloaded_series
        # Neither a season nor a playlist is ever itself a downloads row: a
        # season is expanded into its episodes, and a playlist lives in its
        # own table. Without these two a downloaded season showed "Download"
        # forever, never got the tile badge, and the Season branch of
        # _remove_download was unreachable — the same shape as the playlist
        # bug this line was added for.
        if t == "Season":
            return iid in self._downloaded_seasons
        if t != "Playlist":
            return False
        # The offline library spells a playlist's id with its server in it
        # (two servers hand out the same one), and the badge set holds the
        # catalog's plain ids. Split rather than compared raw, or every
        # playlist tile in the offline library loses its tick -- while every
        # other tile there keeps one.
        from ..constants import split_offline_playlist_id

        return split_offline_playlist_id(iid)[0] in self._downloaded_playlists
    #: Banner widths are rounded up to a multiple of this before they reach
    #: the artwork cache, because the cache keys on exact pixel dimensions and
    #: a continuous width asks for a new picture on every pixel of a drag
    #: (#592). Rounding UP, never down, so a bitmap is never upscaled -- wider
    #: than requested is cropped invisibly, narrower is soft.
    #: 128 rather than web's 100 because these are cache-key pixels, not a CSS
    #: breakpoint. See docs/artwork-pipeline.md section 9.
    BANNER_STEP = 128

    def full_bleed_header(self, item=None):
        """Whether this header runs edge to edge (``backdrop_full_width``).

        Asked once per render and passed to both :meth:`banner_box` and
        ``chrome.header_body``, so the box and the padding around it cannot
        answer differently.

        **No, when the item has no artwork of any kind.** There is nothing to
        bleed: :meth:`backdrop_node` returns a rounded placeholder panel, and
        running that to both edges is a full-width empty grey band across the
        top of the page -- which is not the jellyfin-web look the option is
        for, it is just a bigger version of the thing that look replaces. The
        height is the same either way, so nothing below it moves whichever
        answer this gives. ``item=None`` skips the question, for a caller
        that has not got one.
        """
        from ..conf import settings

        if not getattr(settings, "backdrop_full_width", True):
            return False
        return item is None or self.header_bakes_heading(item)

    #: Most of the viewport a detail header may take. A header is a picture
    #: you look past on the way to the buttons under it, and at the bottom
    #: of the window's height range the 2.67:1 box below was most of the
    #: screen -- so the page opened on artwork with nothing else in view and
    #: everything you came for below the fold.
    BANNER_MAX_H = 0.6

    def banner_box(self, width, full_bleed=None, height=None):
        """The banner's LAID-OUT size: exactly the space it has.

        Deliberately not quantised. The header spans the content width, so
        rounding this up overhangs the scrollbar and rounding it down leaves
        a gap beside content that does reach the edge. What gets quantised is
        the *fetch* -- see ``_banner_fetch_w``.

        Full bleed widens it to the whole scroll viewport -- the window less
        the scrollbar the view reserves, which is the honest full width;
        asking for ``width`` itself overhangs into the bar.

        **The height does not change.** It is still computed from the padded,
        1100-capped width, so a header takes exactly the vertical space it
        took before and nothing below it moves. What the extra width buys is
        more backdrop, not more page: the shape gets wider, and
        ``compose_banner``'s cover-crop takes the difference off the top and
        bottom of the artwork.
        """
        bw = min(width - 2 * chrome.CONTENT_PAD, 1100)
        bh = int(bw * self.BANNER_RATIO)
        if height:
            # Capped against the WINDOW, not the artwork. A short, wide
            # window (a 21:9 monitor, a half-height tiled pane) is exactly
            # where the ratio's own answer eats the page, and the cap only
            # ever bites there -- at 16:9 or taller the 2.67:1 box is already
            # well under it.
            bh = min(bh, int(height * self.BANNER_MAX_H))
        if self.full_bleed_header() if full_bleed is None else full_bleed:
            # -- widen; the height above is what the caller keeps.
            from ..mpvtk.layout import SCROLLBAR_W

            # max(), so a window narrow enough for the padded width to be the
            # wider of the two never *shrinks* the header.
            return max(bw, width - SCROLLBAR_W), bh
        return bw, bh

    def _banner_fetch_w(self, physical_w):
        """Physical width to ask the server for, given the drawn width.

        Rounded UP to a step so a resize stops minting a new request per
        pixel (issue #592) -- the artwork cache keys on exact dimensions, so
        a continuous width meant a continuous stream of misses. Up rather
        than down because the fetched image is *cropped* into the banner by
        compose_banner: larger than needed costs nothing, smaller would have
        to be upscaled.

        Only the fetch. The composed banner is still built at the exact drawn
        size, because that one has to match the box it is drawn in.
        """
        step = self.BANNER_STEP
        if physical_w <= 0:
            return 0
        return int(-(-physical_w // step) * step)

    def header_bakes_heading(self, item):
        """Whether :meth:`backdrop_node` will bake the heading into its
        bitmap — answerable *now*, before any image has arrived.

        The whole point is that it needs no image: both specs are pure
        functions of the DTO the page already has, so a header can reserve
        the right space on its very first paint instead of finding out when
        the bitmap lands. See :meth:`backdrop_node` for what that prevents.

        Called ``has_backdrop`` until the poster fallback below existed, and
        renamed because that stopped being the question: a header with no
        backdrop but a poster to inset draws a banner, bakes its heading,
        and needs the caller *not* to draw one underneath.
        """
        if self.art.server is None:
            return False
        if self.art.source.backdrop_spec(item) is not None:
            return True
        # No backdrop, but there may still be artwork to inset. Asked of the
        # spec rather than of _banner_poster, which fetches.
        return self._header_poster_spec(item) is not None

    def _header_poster_spec(self, item):
        """The spec for a header's inset poster, or None — the DTO half of
        :meth:`_banner_poster`, split out so ``header_bakes_heading`` can ask
        the question without starting a fetch."""
        from ..conf import settings

        if (item or {}).get("Type") == "Episode":
            wanted = settings.detail_episode_image
        else:
            wanted = settings.detail_poster
        if self.art.server is None or not wanted:
            return None
        return self.art.source.image_spec(item, "Primary", 0, inherit=False)

    #: Quantisation step for a header inset poster's fetch. Finer than
    #: BANNER_STEP because it quantises a quarter of the banner's width, so
    #: a 128px step would routinely overshoot the slot by more than half.
    POSTER_STEP = 64

    def _poster_fetch(self, physical):
        """Physical size to ask for, given a drawn size. Rounded UP to
        :data:`POSTER_STEP` -- see :meth:`_banner_fetch_w` for the rule and
        the reason."""
        step = self.POSTER_STEP
        if physical <= 0:
            return 0
        return int(-(-physical // step) * step)

    def _banner_poster(self, item, box, backdrop_spec):
        """``(image or None, cache tag)`` for the poster inset into a header.

        The item's **own** Primary, with no inheritance: on an episode that
        is the still, which is what belongs beside a series backdrop, and
        borrowing the series poster there would draw the same series twice.

        Returns nothing when the poster would *be* the backdrop -- a home
        video whose landscape Primary is already the banner (see
        ``backdrop_spec``'s Primary step). Drawing it inset over itself is
        the one case that looks like a rendering fault rather than a
        feature.
        """
        from ..conf import settings
        from . import live_tv

        # Two settings, chosen by what the artwork *is*. An episode's is a
        # still -- a frame of something the user may not have watched --
        # and somebody avoiding spoilers wants that off with the poster
        # left alone, which one combined setting cannot express.
        if (item or {}).get("Type") == "Episode":
            wanted = settings.detail_episode_image
        else:
            wanted = settings.detail_poster
        if self.art.server is None or not wanted:
            return None, ""
        slot = components.poster_box(box)
        if slot is None:
            return None, ""
        spec = self.art.source.image_spec(item, "Primary", slot[2],
                                          inherit=False)
        if not spec or spec == backdrop_spec:
            return None, ""
        item_id, itype, itag = spec
        # `box` arrives PHYSICAL from backdrop_node and poster_box works in the
        # same units, so rastering again asks for a poster at scale-squared on
        # HiDPI and caches it under a key the drawn size never matches.
        #
        # Quantised for the same reason the banner's own width is, and this is
        # the axis that was left uncovered: the slot is a FRACTION of the
        # banner, so a drag-resize minted a poster request every few pixels --
        # unbounded on a full-bleed header, which has no 1100 cap.
        # Up, never down. See docs/artwork-pipeline.md section 9.
        pw = self._poster_fetch(int(slot[2]))
        ph = self._poster_fetch(int(slot[3]))
        # `pw` only: the request is `maxWidth=pw` (image_url's non-fill
        # branch sends no height -- the apiclient has no max_height), so a
        # key carrying `ph` is a key carrying something the stored bytes do
        # not depend on. `ph` moves with the banner height, which is
        # continuous in the WINDOW height while BANNER_MAX_H bites, so a
        # vertical drag re-downloaded one byte-identical poster under a
        # fresh name per 64px step. Same defect the backdrop just lost.
        key = make_key(item_id, itype, itag, pw, fit="fit")
        url = self.art.source.image_url(self.art.server, item_id, itype,
                                        itag, pw, ph, fill=False)
        img = self._request_image(key, url, (pw, ph))
        if img is None:
            return None, key
        # Plated like every other transparent logo in the app. This used to
        # be reachable only beside a backdrop, where the artwork is a poster
        # or a still; the no-backdrop fallback opened it to a *Program*,
        # whose own `image_spec` last step resolves ChannelId +
        # ChannelPrimaryImageTag -- the channel logo, which is dark ink on
        # transparency by broadcaster convention and is invisible composited
        # straight onto PLACEHOLDER_BG. The guide's channel column and the
        # Schedule tab plate the same file through `_plated`; without this
        # the two screens disagree about it. `logo_plate` stays the single
        # decision point, so #637's two settings are answered once.
        return self._plated(img, live_tv.is_channel_artwork(item)), key

    def backdrop_node(self, item, box, node_id, title=None, meta=None,
                       context=None):
        """A backdrop banner for detail/series headers.

        With ``title`` the heading is *baked into the bitmap* over a bottom
        gradient -- text drawn as ASS would sit under the image, since bitmaps
        composite above all script ASS.

        **The waiting state bakes the same heading over a flat panel**, and
        that is not cosmetic: the heading is inside the banner's fixed box
        when the art is there, so a header that drew it below the banner while
        waiting moved everything under it (play buttons included) the moment
        the image arrived. Composing the placeholder through the same function
        fixes the geometry at the first paint and leaves the title readable if
        the fetch never succeeds.

        A plain placeholder Box comes back only when the item has no artwork
        **of any kind**, because then there is no baked heading to match.
        :meth:`header_bakes_heading` is how a caller tells the two apart --
        *not* the returned node's type, which cannot distinguish "none" from
        "not yet". See docs/artwork-pipeline.md section 6.
        """
        spec = None
        if self.art.server is not None:
            spec = self.art.source.backdrop_spec(item)
        if spec:
            owner_id, itype, tag = spec
            # box is logical (it came off the surface width); the bitmap and
            # everything baked into it are physical.
            pbox = raster(*box)
            key = make_key(owner_id, itype, tag, pbox[0], pbox[1])
            if title:
                key += "|" + make_key(title, meta or "", context or "",
                                      pbox[0], pbox[1])
            # Quantised, so that dragging the window edge does not ask for
            # a new image every pixel (issue #592).
            #
            # This block used to argue that `fill=True` makes the server
            # CROP to the shape asked for, and that asking at the banner's
            # aspect was therefore "the identical picture for a third of
            # the pixels". That was measured and is false -- see below --
            # so the reasoning is gone with the parameter it justified.
            fetch_w = self._banner_fetch_w(pbox[0])
            # **maxWidth, not fill.** Measured on 12.0: the fill parameters do
            # not crop (they cover and return the whole frame), they force a
            # re-encode at four times the bytes, and the height lands in the
            # cache key. The crop is ours to do anyway -- `compose_banner`'s
            # `scale_to_cover` would redo it -- so all we ask the server for is
            # "this picture, no wider than this".
            # See docs/jellyfin-api-notes.md on image requests.
            fetch_key = make_key(owner_id, itype, tag, fetch_w)
            url = self.art.source.backdrop_url(self.art.server, item,
                                               width=fetch_w, fill=False)
            # **The decode box is square, and that is not a typo.** The store
            # fits a decoded image INSIDE the box it is given
            # (`Image.thumbnail`, i.e. contain), while everything below here
            # COVERS -- so a box carrying the banner's own aspect throws away
            # exactly the resolution the cover-crop is about to ask for: a
            # 1920x1080 backdrop contained into 2560x448 comes out 796 wide,
            # and compose_banner then blew that back up 3.2x across a
            # full-bleed header. Bounding the LONG EDGE alone leaves the
            # width intact for anything landscape, which is all
            # `backdrop_spec` will hand back.
            img = self._request_image(fetch_key, url, (fetch_w, fetch_w))
            # The poster is a SECOND fetch with its own arrival time, so it
            # goes in the key: without it the first composition -- backdrop
            # here, poster still loading -- is what the cache serves for
            # ever, and the poster never appears. Its absence is keyed too
            # ("nopo"), or the waiting state and the finished one collide.
            poster, poster_key = self._banner_poster(item, pbox, spec)
            # Keyed on whether the poster IS THERE, not on which poster it
            # would be. _banner_poster answers a key as soon as it knows the
            # spec -- before the bytes arrive -- so keying on that alone
            # gives the waiting composition and the finished one the same
            # key, and the cache serves the poster-less one for ever.
            key += "|" + (poster_key if poster is not None else "nopo")
            if img is not None:
                # Deferred, like the placeholder below: `bitmap` calls this
                # only on a MISS. Composing eagerly meant every repaint of a
                # detail page re-cropped the backdrop, re-drew the heading
                # and — since the inset poster arrived — re-blurred a
                # full-canvas drop shadow, to hand the answer to a cache
                # that already had it.
                b = self.art.strips.bitmap(
                    key,
                    lambda: components.compose_banner(
                        img, pbox, title, meta, context, poster=poster),
                    lsize=box)
                return Image(b["src"], b["iw"], b["ih"], id=node_id,
                             v=b.get("v", 0), w=b["lw"], h=b["lh"])
            if title:
                # Waiting on the artwork: the same heading over a flat
                # panel, so the box the page lays out now is the box it
                # keeps. Keyed apart from the loaded banner ("pending"), or
                # the placeholder would be served from the cache once the
                # real one had been composed and the header would never
                # update. The callable form defers the compose to a cache
                # miss -- this is asked for on most frames of a header that
                # is waiting, and drawn on the first one only.
                pending = "pending|" + key
                b = self.art.strips.bitmap(
                    pending,
                    lambda: components.compose_banner(
                        _flat_image(pbox, theme.PLACEHOLDER_BG),
                        pbox, title, meta, context, poster=poster),
                    lsize=box)
                return Image(b["src"], b["iw"], b["ih"], id=node_id,
                             v=b.get("v", 0), w=b["lw"], h=b["lh"])
        # No backdrop. **A poster is still not stretched across a 2.67:1
        # banner** -- see backdrop_spec, where cropping a 2:3 poster into a
        # strip is rejected for looking like a rendering fault. But the
        # alternative was a bare grey box for every item without key art,
        # which is what this used to draw and what [iw] reported: nothing
        # but a grey box, when the item has a perfectly good poster.
        #
        # So it gets the composition the *waiting* state already used --
        # flat panel, heading baked in, artwork inset at its own aspect --
        # which is the one shape that shows the poster without distorting
        # it. Same call, same geometry, so a header cannot move depending
        # on which of the two it got.
        if title and self._header_poster_spec(item) is not None:
            # **Gated on the SPEC, not on the decoded poster**, and keyed on
            # whether the poster is there yet -- exactly as the backdrop
            # branch above is, and for the reason its docstring gives.
            # header_bakes_heading answers from the spec, which is known on
            # the first paint; the poster is a fetch. Gating this on the
            # image meant that between the two the caller suppressed its
            # heading and the banner had none, so the page drew no title at
            # all -- and if the fetch never succeeded (_request_image gives
            # up after IMG_MAX_ATTEMPTS), no title *ever*. The two questions
            # have to be answered from the same thing.
            pbox = raster(*box)
            poster, poster_key = self._banner_poster(item, pbox, None)
            key = ("noart|" + make_key(title, meta or "", context or "",
                                       pbox[0], pbox[1])
                   + "|" + (poster_key if poster is not None else "nopo"))
            b = self.art.strips.bitmap(
                key,
                lambda: components.compose_banner(
                    _flat_image(pbox, theme.PLACEHOLDER_BG),
                    pbox, title, meta, context, poster=poster),
                lsize=box)
            return Image(b["src"], b["iw"], b["ih"], id=node_id,
                         v=b.get("v", 0), w=b["lw"], h=b["lh"])
        return Box(w=box[0], h=box[1], bg=theme.PLACEHOLDER_BG, radius=6,
                   id=node_id)
    def _tile(self, item, geom, image_type="Primary", parent_item=False,
              inherit=True, labels=None, parent_art=True):
        """One tile. ``parent_item`` draws an Episode as its *series* —
        the show's name and the show's poster instead of the episode's name
        over the episode still — which is what a Latest-TV row is a list of.
        It changes which image is fetched, not the tile's shape: the caller's
        ``geom`` still decides that. ``parent_art=False`` keeps the caption
        and the episode's own ``image_type`` (Upcoming)."""
        ud = item.get("UserData") or {}
        pos = ud.get("PlaybackPositionTicks") or 0
        rt = item.get("RunTimeTicks") or 0
        from . import live_tv

        progress = (pos / rt) if (pos and rt) else 0.0
        if not progress and item.get("IsFolder"):
            # A container has no position of its own and no runtime, so the
            # ratio above is always zero for one. The server computes
            # PlayedPercentage across its children instead -- which for an
            # audiobook folder is exactly "how far through the book am I",
            # the number that makes a shelf of part-read books readable.
            progress = float(ud.get("PlayedPercentage") or 0.0) / 100.0
        recording = live_tv.is_recording_now(item)
        record = live_tv.timer_state(item) or ""
        if item.get("_recording") and not record:
            # A recording DTO carries no timer state; the query it came from
            # is what knows (see LibrarySource.get_recordings), and it still
            # deserves the symbol.
            record = "recording"
        if item.get("Type") == "Program" or recording:
            # How far through the broadcast is, not how far through *you*
            # are — there is no resume point for something airing live. The
            # same bar jellyfin-web draws on an On Now card, and the one
            # thing that says whether you have missed most of it. A finished
            # recording is an ordinary item again and keeps its resume bar,
            # because neither branch applies to it.
            progress = live_tv.program_progress(item) or progress
        if parent_item and parent_art and item.get("Type") == "Episode":
            # The series' poster, via SeriesId/ParentBackdropItemId — see
            # LibrarySource.image_spec. Poster art, so it fits the poster
            # tile the row is already drawing.
            image_type = "ParentPrimary"
        poster, tag, contain = self.poster_for(item, geom, image_type,
                                               inherit=inherit)
        # labels: (show_title, show_year) from the library's view settings.
        # None means "as always", which is both on.
        show_title, show_year = labels or (True, True)
        # Three-line captions are a property of the GEOMETRY, decided once
        # for the whole row (who decides: `TileGeom.caption_lines`) -- a
        # strip is composited at one tile size and one caption band, so it
        # cannot be a per-tile answer. Here it only picks which shape this
        # tile's text takes.
        third = geom.caption_lines >= 3
        title, subtitle = components.tile_lines(item, parent_item,
                                                show_year=show_year,
                                                air_time=not third)
        subtitle2 = components.air_time_line(item) if third else ""
        if third and is_extra(item):
            # Kind, then runtime, empty lines dropped and padded at the end
            # as web's getCardTextLines does -- so an Unknown extra's runtime
            # moves up. `fmt_ticks(0)` is "0:00", hence the guard.
            ticks = item.get("RunTimeTicks")
            lines = [s for s in (subtitle, fmt_ticks(ticks) if ticks else "")
                     if s]
            subtitle, subtitle2 = (lines + ["", ""])[:2]
        if not show_title:
            title = ""
            if not show_year:
                # Both off means no caption at all, and the grid reserves no
                # room for one -- so the second line has to go even where
                # show_year does not govern it (an episode's "Show · S1E2",
                # a listing's channel and time). Otherwise it draws into the
                # row below.
                subtitle = ""
                subtitle2 = ""
        return Tile(
            key=item.get("Id", ""),
            title=title,
            subtitle=subtitle,
            subtitle2=subtitle2,
            poster=poster,
            poster_tag=tag,
            glyph=components.placeholder_glyph(item),
            watched=components.is_watched(item),
            badge=int(ud.get("UnplayedItemCount") or 0),
            tag=components.virtual_episode_label(item) or "",
            progress=progress,
            downloaded=self.is_downloaded(item),
            kind=components.type_indicator_icon(item),
            recording=recording,
            record=record,
            contain=contain,
            live=live_tv.is_channel_artwork(item),
            # Absent unless the query asked for MediaSourceCount *and* there
            # is more than one -- the server leaves the property off at 1.
            sources=int(item.get("MediaSourceCount") or 0),
        )
    def section_heading(self, title, row_id=None, see_all=None):
        """A section title, indented to sit exactly above the first tile.

        Both spellings of the heading are the SAME box, and only the contents
        and the handlers differ. They used to be a bare Text and a padded Box,
        which meant a linked row's title sat 6px right and 2px down of a plain
        one and the whole row measured 4px taller -- so on a page that mixes
        them (the home screen: Next Up links, Continue Watching does not) the
        titles jogged sideways row to row.

        Callers that draw a heading with no carousel under it (the home
        screen's Live TV button row) take it from here rather than
        open-coding the indent, which is how they drifted apart before.
        """
        title_size = theme.heading_size()
        inner: list = [Text(title, size=title_size, bold=True)]
        link: dict = {}
        if see_all is not None:
            # jellyfin-web's chevron: the heading becomes the link to the
            # full listing, because a row is a top-N of something and this
            # is the only route to the rest of it.
            #
            # A Box with on_click, not a bare Text, so the toolkit picks it
            # up: renderer.lua's nav_candidates collects any node carrying
            # click, which is what makes the heading a D-pad target with a
            # focus ring for free. We draw it in every layout -- web hides
            # it in its TV layout, but that is web having two layouts and
            # hiding the affordance in one, not a judgement that a remote
            # cannot use it.
            # The gap below is proportional and not the 2 it was: at 2 the
            # chevron's clearance was whatever right-side bearing the last
            # glyph happened to have, so "On Now >" looked spaced and
            # "Recently Added in Auto Collections>" looked like a typo.
            inner.append(Icon("chevron_right", int(title_size * 0.9),
                              color=theme.TEXT_FG))
            link = {"id": "%s-more" % row_id,
                    "hover": {"fill": theme.BUTTON_ACTIVE},
                    "on_click": see_all}
        # The leading Spacer, not padding on the Row: a heading is one child
        # of an UNPADDED column (see chrome.split_bleed) so that the strip
        # below it can reach the window edge, which means the margin has to
        # be drawn rather than inherited. Less RING_PAD, so that the box's
        # own padding lands the TEXT on the margin and leaves the hover ring
        # hanging outside it -- the same trade `hscroll_row` makes.
        return Row([Spacer(w=max(0, chrome.CONTENT_PAD - RING_PAD)),
                    Box(inner, direction="row", align="center",
                        gap=max(6, title_size // 4), pad=(RING_PAD, 2),
                        radius=6, **link)],
                   align="center")

    def tile_row(self, title, items, row_id, geom=None, image_type="Primary",
                  on_click=None, parent_item=False,
                  inherit=True, see_all=None, autofocus_first=False,
                  lazy=False, parent_art=True):
        """A titled horizontal carousel, full width.

        The strip runs edge to edge and carries its own margins *inside* the
        scroll viewport, so the first tile starts at the page margin and a
        paged one travels out to the window edge instead of being clipped
        there. jellyfin-web does exactly this -- the same `padded-left` on
        `.sectionTitleContainer` and on `.emby-scroller`, which is padding
        and therefore scrollable. ``parent_item`` is passed through to the
        tiles (see ``_tile``).

        The returned block is marked :func:`chrome.bleed`, which is what lets
        a page put it in an otherwise padded column.

        ``lazy`` returns a stand-in instead: the same heading and the same
        scroll container around a blank of the strip's exact size, asking
        for no artwork, which :meth:`window_rows` swaps for the real row
        when it comes near the viewport.
        """
        geom = geom or self.art.geom
        if lazy:
            args = (title, items, row_id)
            kw = dict(geom=geom, image_type=image_type, on_click=on_click,
                      parent_item=parent_item, inherit=inherit,
                      see_all=see_all, autofocus_first=autofocus_first,
                      parent_art=parent_art)
            n = len(items)
            stand_in = self._tile_row(
                title, items, row_id, geom, see_all,
                Spacer(w=n * geom.tile_w + (n - 1) * geom.gap if n else 1,
                       h=geom.strip_h))
            stand_in._jms_realize = lambda: self.tile_row(*args, **kw)
            return stand_in
        return self._tile_row(
            title, items, row_id, geom, see_all,
            self.image_map(items, row_id, geom, image_type,
                           on_click=on_click, parent_item=parent_item,
                           inherit=inherit,
                           autofocus_first=autofocus_first,
                           parent_art=parent_art))

    def _tile_row(self, title, items, row_id, geom, see_all, content):
        heading = self.section_heading(title, row_id, see_all)
        buttons = self.page_buttons(row_id, len(items), geom)
        if buttons is not None:
            # jellyfin-web's placement: the pair rides the section heading,
            # right-aligned (`.emby-scrollbuttons.padded-right`). Nothing
            # overlaps the artwork, which is the whole point of this mode --
            # no compositing question to answer, and the buttons get hover
            # and a disabled state for free.
            #
            # The trailing Spacer mirrors the indent the title got, so the
            # arrows sit off the window edge by the page margin.
            heading = Row(list(heading.children)
                          + [Spacer(flex=1)] + buttons
                          + [Spacer(w=chrome.CONTENT_PAD)],
                          # An explicit width, because a Column sizes each
                          # child to what it *measures* unless told to
                          # stretch, and a Row of a title plus a flex spacer
                          # measures to just the title -- which parked the
                          # pair immediately after the heading text instead
                          # of at the far edge.
                          align="center", w=self.row_view_w())
        return chrome.bleed(Column(
            [
                heading,
                self.hscroll_row(content, row_id,
                                 geom.strip_h + 2 * RING_PAD,
                                 len(items), geom),
            ],
            gap=TITLE_GAP,
        ))
    def window_rows(self, blocks, scroll_id, size, gap, pad=0):
        """``blocks`` with every lazy :meth:`tile_row` that is within a
        screen of the viewport made real -- :meth:`row_window`'s rule, for a
        stack of carousels rather than a grid.

        Without it a screen of carousels asks for every poster on it at
        every build, and past the decoded-image budget (a home screen with
        a dozen libraries on a HiDPI display) each build evicts the art the
        last one fetched: rows flash between placeholders and posters.
        ``blocks`` is the scroll's direct children; the page must also
        repaint on scroll (``ScrollState.on_scroll``), or rows that scroll
        into the window are never made real.
        """
        from ..mpvtk.layout import measure

        vh = max(240.0, float(size[1]))
        top = self.scroll.offset(scroll_id)
        lo, hi = top - vh, top + 2 * vh
        out, y = [], float(pad)
        for b in blocks:
            if b is None:
                continue
            h = measure(b)[1]
            realize = getattr(b, "_jms_realize", None)
            if realize is not None and y + h >= lo and y <= hi:
                b = realize()
            out.append(b)
            y += h + gap
        return out

    def header_offset(self, header):
        """Exact content-y of the first tile row that follows ``header`` in a
        ``Column(pad=CONTENT_PAD, gap=GRID_GAP)``: the top pad, each header
        item's measured height, and one gap after each. This is the snap offset
        for a snapping grid — the virtualizer's approximate ``head_h`` would
        land a stop a few px short and leave the previous row's caption (its
        year label) peeking at the top edge. ``header`` may be empty (grid
        fills the scroll), and None entries are dropped to match Column."""
        from ..mpvtk.layout import measure

        hs = [h for h in header if h is not None]
        return (chrome.CONTENT_PAD
                + len(hs) * GRID_GAP
                + sum(measure(h)[1] for h in hs))
    def row_window(self, size, geom, scroll_id, head_h=0):
        """``(first, last)`` grid row indexes that get composited: the
        viewport plus a screen of slack either side.

        Public because the *page* needs the same answer. A windowed grid
        fetches the items it is about to draw (Paginator.window), and asking
        that question a second way is how the rows drawn and the rows
        fetched come to differ.
        """
        rh = geom.strip_h + GRID_GAP
        vh = max(240.0, float(size[1]))
        top = max(0.0, self.scroll.offset(scroll_id) - head_h)
        return int(max(0.0, top - vh) // rh), int((top + 2 * vh) // rh)

    def grid_of(self, items, prefix, size, geom=None,
                 image_type="Primary", scroll_id=None, head_h=0,
                 on_click=None, inherit=True, labels=None):
        """Tile rows for a vertical grid.

        With ``scroll_id`` the rows are **virtualized**: only those within a
        screen of the viewport are composited, the rest become fixed-height
        Spacers. Without it a long library blows past both the strip cache and
        mpv's 63-overlay budget, which showed up as tiles that came back blank
        after scrolling away and back."""
        geom = geom or self.art.geom
        cols = self.cols(size[0], geom)
        # (There was a `heading` parameter here that no caller ever passed.
        # The one page that wants a heading over its grid draws it itself,
        # outside the scroll, which is also what keeps head_h honest.)
        rows = []
        nrows = (len(items) + cols - 1) // cols
        first, last = 0, nrows - 1
        if scroll_id is not None:
            first, last = self.row_window(size, geom, scroll_id, head_h)
        for r in range(nrows):
            if first <= r <= last:
                start = r * cols
                rows.append(self.image_map(items[start:start + cols],
                                            "%s-%d" % (prefix, start),
                                            geom, image_type,
                                            on_click=on_click,
                                            inherit=inherit,
                                            labels=labels,
                                            # Grid rows share one bounded blank
                                            # shape, so composite them off the
                                            # loop thread (see StripStore.strip).
                                            async_=scroll_id is not None))
            else:
                rows.append(Spacer(h=geom.strip_h))
        if not items:
            rows.append(Text(_("Nothing here."), size="large",
                             color=theme.SUBTLE_FG))
        return rows

    def image_map(self, items, prefix, geom=None, image_type="Primary",
                   on_click=None, async_=False, parent_item=False,
                   inherit=True, labels=None, autofocus_first=False,
                   parent_art=True):
        geom = geom or self.art.geom
        # A None is a slot a windowed list has not filled yet (see
        # pagination.spread). It still occupies its place -- the row is the
        # right height and the item after it is in the right column -- and
        # draws as an empty tile. The key is the column rather than the
        # index, so every unfilled slot in the library shares one cached
        # blank instead of minting one per position.
        tiles = [self._tile(it, geom, image_type, parent_item, inherit,
                            labels, parent_art=parent_art)
                 if it else Tile(key="_pending%d" % n)
                 for n, it in enumerate(items)]
        s = self.art.strips.strip(tiles, geom, async_=async_)
        regions = []
        act = on_click or self.on_open
        chip = None
        # **An item can legitimately appear twice in one row**, and the id is
        # built from its item id -- so two tiles got one id, and `layout`'s
        # duplicate-id warning says what that costs: "renderer state and events
        # will target only the last occurrence". Hovering or clicking the FIRST
        # of the pair drove the second. Seen on Cast & Crew (one person, two
        # credits), but a playlist or a queue can hold the same track twice.
        #
        # Disambiguated by position, and ONLY for a key that really repeats:
        # the id is what hover and spatial focus are tracked by, so suffixing
        # everything would rename every hit region in the app for a case that
        # almost never happens.
        repeated = Counter(r["key"] for r in s["regions"])
        for i, (r, it) in enumerate(zip(s["regions"], items)):
            if not it:
                continue        # nothing to open, nothing to hover
            rid = "%s-%s" % (prefix, r["key"])
            if repeated[r["key"]] > 1:
                rid = "%s-%d" % (rid, i)
            playable = self.on_play is not None and self.can_play(it)
            regions.append(dict(
                r,
                id=rid,
                on_click=(lambda i=it: act(i)),
                on_context=(lambda x, y, i=it: self.on_context(i, x, y)),
                # Only tiles that would DO something with a hover ask to hear
                # about one: a row of people or genres is not worth a scene
                # rebuild per tile the pointer crosses.
                on_hover=((lambda _v=None, k=rid: self.set_hover(k))
                          if playable else None),
                on_hover_end=((lambda k=rid: self.end_hover(k))
                              if playable else None),
                # The page's default for a keyboard/remote arrival. Only
                # ever the first tile: it is "where this row starts", not a
                # judgement about the item.
                autofocus=(autofocus_first and i == 0),
            ))
            if playable and self._hover == rid:
                chip = self._play_chip(rid, it, r, geom)
        # **A named id, because the renderer keys its overlay slots by it.**
        # An unnamed node is identified by its PATH in the tree, and the chip
        # below wraps this one in a Stack -- so the row's id changed the
        # moment the pointer arrived on it. To the renderer that is a bitmap
        # departing and an unrelated one arriving, not a row that is still
        # there: the whole strip is re-issued into a fresh slot on every
        # hover in and out. Crossing from one row to the next re-uploaded
        # both of them -- up to 31 MiB each at 4K (see StripStore.MAX_BYTES)
        # -- for a visual change the size of a coin.
        #
        # Not `prefix + "-strip"`: a region is `prefix + "-" + tile key`, so
        # a hyphen puts the row's own node in the same namespace as the
        # tiles in it -- both for a collision and for everything that reads
        # a row's ids back by that prefix.
        node = ImageMap(s["src"], s["iw"], s["ih"], regions=regions,
                        id="%s#strip" % prefix,
                        v=s.get("v", 0), w=s["lw"], h=s["lh"])
        if chip is None:
            return node
        # Inside the strip's own rect, so it travels with the row when a
        # carousel scrolls -- a Stack around the HScroll would leave the chip
        # parked in mid-air over whatever slid under it.
        return Stack([node, chip], w=s["lw"], h=s["lh"])

    def _play_chip(self, region_id, item, region, geom):
        """The round play button drawn over the hovered tile.

        Centred on the ARTWORK rather than the tile: the region includes the
        caption block underneath, and a chip centred on that sits visibly low
        on the picture.
        """
        cid = region_id + self.CHIP_SUFFIX
        # Grown around its own centre, so the pointer that triggered the
        # growth is still inside afterwards -- a chip that grew downwards
        # would slide out from under the pointer, un-hover itself, shrink,
        # and do it again.
        hot = self._hover_node == cid
        size = int(max(CHIP_MIN, min(CHIP_MAX,
                                     min(geom.tile_w, geom.tile_h)
                                     * CHIP_FRACTION))
                   * (CHIP_HOT_SCALE if hot else 1.0))
        # Lazily: the chip is re-derived on every build of the strip it sits
        # on, and there are only ever two of them per size. Handing the store
        # a finished 3x supersample to throw away is the whole cost of a
        # hover repaint.
        bm = self.art.strips.bitmap(
            ("play-chip", px(size), hot),
            lambda: _play_chip_bitmap(size, hot=hot),
            lsize=(size, size))
        dx = region["x"] + (geom.tile_w - size) / 2
        dy = region["y"] + (geom.tile_h - size) / 2
        return Image(bm["src"], bm["iw"], bm["ih"], v=bm.get("v", 0),
                     w=bm["lw"], h=bm["lh"],
                     id=cid,
                     anchor="nw", dx=dx, dy=dy,
                     on_click=lambda: self.on_play(item),
                     # The tile's own menu, because the chip covers the
                     # middle of the artwork and a hit test answers with one
                     # node: without this, right-clicking a poster does
                     # nothing whenever the pointer is where the chip put
                     # itself -- which is exactly where a pointer resting on
                     # a tile tends to be.
                     on_context=(lambda x, y, i=item:
                                 self.on_context(i, x, y)),
                     # It has to hear its own hover -- see CHIP_SUFFIX.
                     on_hover=lambda _v=None, k=cid: self.set_hover(k),
                     on_hover_end=lambda k=cid: self.end_hover(k))
    def row_view_w(self):
        """Laid-out width of a carousel's scroll viewport. Both the overflow
        test and the paging arithmetic measure against this.

        The whole window: a row is full width and holds its margins inside
        the viewport, so nothing is subtracted here. ``page_geometry`` is
        where ``ROW_LEAD`` enters the arithmetic."""
        return self.art._size[0] if self.art._size else 1280

    def _page_state(self, row_id, count, geom):
        """``(view, prev_target, next_target)`` for a carousel's page buttons,
        or ``None`` when it should not have any.

        A ``None`` target is an end stop, i.e. a disabled button. Computed once
        and shared by both arrow modes so the two cannot disagree about whether
        a row overflows.
        """
        view = self.row_view_w()
        content_w = (2 * ROW_LEAD + count * geom.tile_w
                     + max(0, count - 1) * geom.gap)
        if content_w <= view or self.nav_mode():
            # keyboard/remote navigation auto-scrolls the row as focus moves,
            # so pointer paging buttons would be dead weight
            return None
        offset = self.scroll.offset(row_id)
        return (view,
                page_target(offset, -1, view, count, geom),
                page_target(offset, 1, view, count, geom))

    def page_buttons(self, row_id, count, geom):
        """The heading-row page buttons (``header`` arrow mode), or ``None``.

        jellyfin-web's design, and the default: the pair sits in the section
        heading rather than on the artwork, so it can be an ordinary pair of
        flat HUD-style buttons — hover works, and an exhausted direction dims
        instead of misleading. ``None`` for themes in ``overlay`` mode, whose
        buttons are drawn by :meth:`hscroll_row` instead.
        """
        if (theme.active() or {}).get("arrow_mode", "header") != "header":
            return None
        state = self._page_state(row_id, count, geom)
        if state is None:
            return None
        view, prev_to, next_to = state

        def button(icon, node_id, direction, target, label):
            # Disabled is a dimmed glyph and no hover wash, but the callback
            # stays bound: page_row re-reads the live offset and no-ops at an
            # end stop anyway, so an unbound button would only be *less*
            # correct — `target` is a build-time snapshot and can be up to
            # ScrollState.STEP behind by the time the click lands. Dropping
            # on_click would also drop the node entirely (Box emits one only
            # when it has a bg, a border or a click), taking the id with it.
            off = target is None
            return Button("", id=node_id, icon=icon, flat=True,
                          icon_size=22, tip=label,
                          fg=(theme.mix(theme.SUBTLE_FG, theme.WINDOW_BG,
                                        0.5) if off else theme.TEXT_FG),
                          hover=None if off else {"fill": theme.ACCENT,
                                                  "circle": True},
                          repeat=not off,
                          # Pointer-only: nav mode drops these buttons
                          # (_page_state), so a key that focused one lost
                          # focus on the next frame.
                          nav_skip=True,
                          on_click=lambda: self.page_row(
                              row_id, direction, count, geom))

        return [button("chevron_left", row_id + "-pl", -1, prev_to,
                       _("Previous")),
                button("chevron_right", row_id + "-pr", 1, next_to,
                       _("Next"))]

    def hscroll_row(self, content, row_id, h, count, geom):
        """An HScroll, with ◀ ▶ page buttons floating over its edges in the
        ``overlay`` arrow mode.

        Those arrows genuinely overlay the poster strip: a Stack layers them on
        top, and each is a composited BITMAP, which is the only thing that can
        draw *over* a strip and alpha-blend with it (bitmaps composite above
        all script ASS — GUIDE §6). They hold-repeat while pressed, fade at an
        end stop, and are omitted when the row doesn't overflow.

        In the default ``header`` mode there is nothing over the strip at all —
        :meth:`page_buttons` puts the pair in the section heading instead.

        The strip is inset vertically by RING_PAD so a tile's hover ring has
        room inside the viewport; the renderer clips it to the container, and
        without the inset its top edge was shaved off under the heading
        above."""
        state = self._page_state(row_id, count, geom)
        # Watch the container only when it has page buttons, and only for
        # end-stop crossings. Without a watch the renderer scrolls the row
        # entirely on its own and never tells Python, so the buttons' disabled
        # state was frozen at whatever the first build saw — back permanently
        # dim, forward permanently lit, however far the row had been paged.
        watch = None
        if state is not None:
            watch = (lambda off, mx, rid=row_id:
                     self.scroll.on_scroll(rid, off, mx, edges_only=True))
        # Restored, like any other container the browser parks on the way
        # out -- a row you had paged to the end of comes back paged to the
        # end. It is also what keeps ScrollState.offset honest on the frame a
        # screen returns: it answers for an unmet container with the parked
        # value, and that is only true of a container the scene puts back.
        # ROW_LEAD on the x, RING_PAD on the y, and the x half is INSIDE
        # the scroll: that is what makes the page margin a starting point
        # rather than a clip, so a paged tile runs out to the window edge.
        # Both sides, as `.emby-scroller` pads both.
        scroll = HScroll(Box([content], pad=(ROW_LEAD, RING_PAD)),
                         id=row_id, h=h, flex=1, on_scroll=watch,
                         offset=self.scroll.pending(row_id))
        if state is None or (theme.active() or {}).get(
                "arrow_mode", "header") != "overlay":
            return Row([scroll], h=h)
        _view, prev_to, next_to = state

        def arrow(node_id, direction, anchor, target):
            # "w"/"e" centre on the whole strip, which includes the caption
            # block under the tile; shift up by half of it so the arrow sits
            # on the artwork.
            dy = -(geom.strip_h - geom.tile_h) / 2
            # A round arrow needs more clearance than a square one: its circle
            # reads as sitting ON the artwork, so leaving it at the ring
            # padding looked shoved against the window edge (a square button
            # squares off into the edge and does not).
            dx = ARROW_INSET if anchor == "w" else -ARROW_INSET
            off = target is None
            img = _arrow_bitmap(direction, disabled=off)
            bm = self.art.strips.bitmap(
                ("carousel-arrow", direction, px(ARROW_W), off), img,
                lsize=(ARROW_W, ARROW_W))
            # No hover glow here on purpose: a halo would have to be ASS,
            # and mpv composites overlay bitmaps ABOVE all script ASS
            # (GUIDE §6) — over a poster strip the glow simply disappears
            # under the artwork. It would have to be baked into the bitmap.
            # Bound in both states, as in page_buttons: page_row re-checks the
            # live offset, so a faded arrow clicked just as the row came off
            # its end stop still does the right thing.
            return Image(bm["src"], bm["iw"], bm["ih"],
                         v=bm.get("v", 0), w=bm["lw"], h=bm["lh"],
                         id=node_id, anchor=anchor, dx=dx, dy=dy,
                         repeat=not off, nav_skip=True,
                         on_click=lambda: self.page_row(row_id, direction,
                                                        count, geom))

        return Stack([
            scroll,
            arrow(row_id + "-pl", -1, "w", prev_to),
            arrow(row_id + "-pr", 1, "e", next_to),
        ], h=h)
    def page_row(self, row_id, direction, count, geom):
        """Page a carousel one screenful of whole tiles (jellyfin-web's
        ``scrollerItemSlideIntoView``; see :func:`page_target`).

        The offset is re-read from the renderer here rather than reused from
        build time: a scroll shorter than ``ScrollState.STEP`` never triggered
        a rebuild, so the built-in copy can be that far behind at the moment of
        a click — and paging from a stale offset lands on the wrong tile.
        """
        app = self.get_app()
        if app is None or not hasattr(app, "scroll_to"):
            return
        self.scroll.refresh(app)
        target = page_target(self.scroll.offset(row_id), direction,
                             self.row_view_w(), count, geom)
        if target is None:
            return
        app.scroll_to(row_id, target, ms=PAGE_SLIDE_MS)
    #: How much width a justified row may leave over, in logical px. The
    #: gap is quantised so that it changes about once per this many pixels
    #: of window travel, and so that no more than this is left on the right.
    #:
    #: Both, from one number, and that is the point. The gap is part of the
    #: strip cache key -- it is baked into the row's bitmap -- so a gap that
    #: followed the window pixel-for-pixel would recomposite every visible
    #: row on every frame of a drag-resize (7-19ms each, measured, on a
    #: worker pool behind placeholder cards). Quantising fixes that, but a
    #: FIXED step does not: the leftover it allows is the step times the
    #: number of gaps, so at fifteen columns an 8px step swallowed the whole
    #: correction and the row was not justified at all. Deriving the step
    #: from the budget instead makes both the residual and the recomposite
    #: cadence independent of how many columns there are.
    JUSTIFY_SLACK = 32

    def justified_gap(self, w, geom, cols=None):
        """``geom`` with its gap widened to take up the slack, so a row runs
        from margin to margin instead of leaving the remainder on one side.

        The alternative to centring (:meth:`grid_pad`), and the difference is
        which number stays still: centring keeps the tiles evenly placed and
        makes BOTH margins move with the window, justifying keeps the margins
        pinned at CONTENT_PAD and moves the tiles apart. A page margin that
        changes as you resize is the more noticeable of the two, because it
        is the edge every other element on the page lines up against.
        """
        cols = self.cols(w, geom) if cols is None else cols
        if cols < 2:
            return geom            # no gap to widen, and no division by zero
        gaps = cols - 1
        slack = max(0, self.body_w(w) - (cols * geom.tile_w
                                         + gaps * geom.gap))
        # A gap may at most double. With only three or four columns the
        # slack per gap is enormous -- a 1024px window fits three landscape
        # tiles and has 250px left over, which spread evenly is a 126px gap
        # -- and tiles that far apart have stopped reading as a row. Past the
        # cap the remainder stays on the right, which is the honest answer:
        # at that column count nothing absorbs it, and "center" is the
        # setting for somebody who would rather move the margins than look
        # at it.
        slack = min(slack, geom.gap * gaps)
        step = max(1, self.JUSTIFY_SLACK // gaps)
        # Rounded DOWN to a step: rounding up would make the row wider than
        # the space it was measured to fit in, which is a clipped last
        # column -- and `grid_of` re-asks cols() with the geometry handed
        # back, so the two answers have to agree.
        extra = (slack // gaps) // step * step
        if extra <= 0:
            return geom
        return dataclasses.replace(geom, gap=geom.gap + extra)

    def grid_layout(self, w, geom, cols=None):
        """``(horizontal pad, geom)`` for a grid, per ``grid_fill``.

        A grid of fixed-size tiles almost never divides the width exactly,
        and the three settings are three answers to where the remainder goes:

        * ``justify`` -- into the gaps. Margins stay pinned at CONTENT_PAD on
          both sides, which is the edge every other element on the page lines
          up against; the tiles move apart instead.
        * ``center`` -- split between the two margins. The tiles keep their
          spacing and both margins move with the window.
        * ``off`` -- all of it on the right, which is what this did before
          any of them existed.

        One call rather than a pad here and a geometry there, because the two
        answers are exclusive and a caller that mixed them would double-count
        the same slack.
        """
        from ..conf import settings

        mode = getattr(settings, "grid_fill", "justify")
        if mode == "center":
            return self.grid_pad(w, geom, cols), geom
        if mode == "justify":
            return chrome.CONTENT_PAD, self.justified_gap(w, geom, cols)
        return chrome.CONTENT_PAD, geom

    def grid_pad(self, w, geom, cols=None):
        """Horizontal padding for a grid, so its two margins match.

        A whole number of tiles rarely divides the width exactly, and the
        remainder used to land entirely on the right -- at some sizes most of a
        tile's width down one side, which reads as misalignment rather than as
        a grid fitting what it can.

        Measured against ``body_w`` (inside the scrollbar gutter) because the
        bar is furniture the reader can see. Returned as a padding rather than
        applied to the rows, so the header moves with it and the title stays
        aligned with the first tile. See docs/artwork-pipeline.md section 7.
        """
        cols = self.cols(w, geom) if cols is None else cols
        used = cols * geom.tile_w + max(0, cols - 1) * geom.gap
        return chrome.CONTENT_PAD + max(0, self.body_w(w) - used) // 2

    def cols(self, w, geom):
        # _body_w, not w - 32: grids sit in the same padded scroll column,
        # so ignoring the scrollbar fits one tile too many at some widths
        # and the last one is clipped.
        return max(1, int(
            (self.body_w(w) + geom.gap) // (geom.tile_w + geom.gap)))
    def item_list(self, rows, prefix, on_click, scroll_id=None, head_h=0):
        """A library as a plain table -- jellyfin-web's List view type.

        Deliberately without an art column, unlike ``track_list``: the point
        of choosing this view is that the artwork was not helping, and it is
        also what makes it cheap — no strips, and no overlays to spend.

        **Virtualized all the same.** "No overlays" was read as "no need to
        virtualize", and it is only half the cost: a row is still a Row, two
        margin Spacers and three cell Boxes to build, lay out and serialize,
        on the loop thread, every repaint. Infinite scroll grows this list
        without bound and List view is the one people pick *because* the
        library is large — at 2000 rows that measured ~8k nodes, 85ms and
        1.4MB per push, repeated every 120px of scroll.
        """
        columns = [{"label": _("Name"), "flex": 4},
                   {"label": _("Year"), "w": 80},
                   {"label": _("Length"), "w": 110, "align": "right"}]
        table_rows = []
        for i, row in enumerate(rows):
            # A row with no item is a slot a windowed list has not filled
            # yet (see pagination.spread). It keeps its place -- the row
            # index IS the item's position -- and does nothing, the way
            # image_map drops the hit region for a hole rather than
            # handing back one that opens None.
            item = row.get("item")
            table_rows.append({
                "id": "%s-%d-%s" % (prefix, i, (item or {}).get("Id", "")),
                "cells": row["cells"],
                "on_click": ((lambda i=i: on_click(i)) if item else None),
                "on_context": ((lambda x, y, it=item:
                                self.on_context(it, x, y)) if item else None),
            })
        return Table(columns, table_rows, row_h=TRACK_ROW_H,
                     id=(scroll_id or prefix) + "-table",
                     hover_bg=theme.BUTTON_ACTIVE,
                     virtual=self.list_virtual(scroll_id, head_h))

    def list_virtual(self, scroll_id, head_h=0):
        """The ``virtual`` spec a table gets: the same window ``track_list``
        computes, and for the same reason minus the overlays. None when the
        caller names no scroll container -- without one there is no live
        offset to window against."""
        if scroll_id is None or getattr(self.art, "_size", None) is None:
            return None
        return {"offset": max(0.0, self.scroll.offset(scroll_id) - head_h),
                "height": float(self.art._size[1])}

    def list_window(self, count, scroll_id, head_h=0):
        """``(first, last)`` table rows an ``item_list`` materializes.

        The list view's ``row_window``, and public for the same reason: a
        windowed page fetches the rows it is about to draw, and asking that
        question a second way is how the two come to differ."""
        return virtual_window(self.list_virtual(scroll_id, head_h),
                              TRACK_ROW_H, count)

    def track_list(self, tracks, prefix, on_play, playing_id=None,
                    selected=None, on_select=None, album=True,
                    art=False, scroll_id=None, head_h=0, menu=False,
                    watched=False):
        """Tabular track list (album, playlist, queue, search songs).

        Uses the toolkit's Table so header and cells come from one column
        spec — hand-laid Rows drifted out of alignment as soon as a cell's
        text width changed.

        With ``on_select`` the row click selects (mods-aware) and the first
        column becomes a play button, so a selectable list still has a
        one-click way to jump to a track. Without it, clicking the row plays.

        ``art=True`` adds a leading album-art thumbnail column — useful in
        mixed-album lists (playlists); redundant on an album page.

        ``watched=True`` adds a leading tick column for entries that have
        been played. Off by default because it is dead weight on a music
        playlist, where nobody tracks which songs they have heard — but on
        an audiobook it is the whole state of the thing: which chapters are
        behind you is what Resume is computed from, and without it marking
        one had no visible effect at all.
        """
        selected = selected or set()
        columns = []
        if watched:
            columns.append({"label": "", "w": 26})
        if art:
            columns.append({"label": "", "w": 32})
        columns += [{"label": "#", "w": 46, "align": "right"},
                    {"label": _("Title"), "flex": 3},
                    {"label": _("Artist"), "flex": 2}]
        if album:
            columns.append({"label": _("Album"), "flex": 2})
        columns.append({"label": _("Time"), "w": 70, "align": "right"})

        def first_cell(i, tr):
            if on_select is None:
                return str(tr.get("IndexNumber") or (i + 1))
            return Box([Icon("play_arrow", 16,
                             color=theme.ACCENT if tr.get("Id") == playing_id
                             else theme.SUBTLE_FG)],
                       id="%s-play-%d" % (prefix, i), w=40, h=26,
                       # justify centres along the row's main axis; align
                       # alone only centred it vertically, leaving the glyph
                       # packed against the left edge of the button.
                       direction="row", align="center", justify="center",
                       radius=4,
                       hover={"fill": theme.BUTTON_ACTIVE},
                       on_click=lambda i=i: on_play(i))

        # Virtualize against the live scroll offset. Not just a repaint
        # cost: with art=True each visible row is one mpv overlay, and a
        # few hundred tracks would blow the 63-overlay budget outright.
        virtual = None
        if scroll_id is not None and self.art._size is not None:
            virtual = {"offset": max(0.0, self.scroll.offset(scroll_id) - head_h),
                       "height": float(self.art._size[1])}
        # The window has to be known HERE, not just inside Table: art cells
        # composite a bitmap into the 48-entry strip LRU as they are built,
        # so building them for every row of a long playlist evicted (and
        # freed the backing buffer of) the very rows on screen — they drew
        # blank, deterministically, on every repaint.
        art_first, art_last = virtual_window(virtual, TRACK_ROW_H,
                                             len(tracks))

        rows = []
        for i, tr in enumerate(tracks):
            if not tr:
                # A slot a windowed list has not filled yet (see
                # pagination.spread). It keeps its place -- the row index IS
                # the track's position -- and does nothing: no handlers, no
                # art cell to composite, the same treatment image_map and
                # item_list give a hole.
                cells = ([""] if watched else []) + \
                    ([self._art_placeholder()] if art else []) + \
                    ["", "", ""] + ([""] if album else []) + [""]
                rows.append({"id": "%s-%d" % (prefix, i), "cells": cells})
                continue
            playing = playing_id is not None and tr.get("Id") == playing_id
            cells = [first_cell(i, tr), tr.get("Name", ""), components.track_artists(tr)]
            if art:
                cells.insert(0, self.art_cell(tr)
                             if art_first <= i < art_last
                             else self._art_placeholder())
            if watched:
                # An Icon, not a "✓" glyph: this is a Table cell drawn by
                # the renderer rather than baked into a strip bitmap, so it
                # gets the same check every other control in the app uses.
                cells.insert(0, Icon("check", 15, color=theme.ACCENT)
                             if components.is_watched(tr) else "")
            if album:
                cells.append(tr.get("Album", "") or "")
            cells.append(components.track_duration(tr))
            row = {
                "id": "%s-%d" % (prefix, i),
                "selected": i in selected or playing,
                "cells": cells,
                "on_click": ((lambda mods, i=i: on_select(i, mods))
                             if on_select is not None
                             else (lambda i=i: on_play(i))),
            }
            if on_select is not None:
                # A selectable list's row click SELECTS, so the only way to
                # play was the little arrow in the first column. Double-click
                # is what every media app does, and Table has carried on_dbl
                # unused since it was written.
                row["on_dbl"] = lambda i=i: on_play(i)
            if menu:
                # Right-click a track for the same menu a tile gets. Tiles
                # have had this all along; a Table row never asked for it, so
                # every music playlist lost Play/Queue/Favorite/Download —
                # and per-track "Remove from Playlist" entirely, leaving only
                # the bulk editor.
                row["on_context"] = (
                    lambda x, y, tr=tr: self.on_context(tr, x, y))
            rows.append(row)
        return Table(columns, rows, size="normal", row_h=TRACK_ROW_H,
                     hover_bg=theme.BUTTON_ACTIVE, virtual=virtual)
