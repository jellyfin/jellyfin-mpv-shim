"""A TV library's Upcoming screen (#789).

jellyfin-web's ``tvupcoming``: ``GET /Shows/Upcoming`` scoped to the
library, one row per air day in the order the server sends, landscape cards
captioned with their series. Reached from the TV grid's Upcoming door,
which is offered only when the source can answer -- the offline catalog
holds no unaired episodes.
"""

from ...i18n import _
from ...mpvtk.widgets import Column, VScroll
from .. import live_tv
from ..components import chrome
from ..tile_renderer import GRID_GAP
from .base import Page


class UpcomingPage(Page):
    kind = "upcoming"

    def load(self, epoch):
        route = self.route
        source = self.ctx.source
        srv = route.get("server") or self.ctx.server
        parent = route.get("parent_id")

        def work():
            return source.get_upcoming(srv, parent)

        self.route_async(work,
                         lambda items: route.__setitem__("_data", items),
                         epoch)

    def render(self, size):
        items = self.route.get("_data")
        if items is None:
            return chrome.busy()
        if not items:
            return chrome.error(_("No upcoming episodes."))
        art = self.ctx.art
        groups = live_tv.group_by_day(items, fallback=_("Upcoming"),
                                      key="PremiereDate")
        built = [art.tiles.tile_row(label, row, "upcoming-%d" % i,
                                    geom=art.geom_wide, image_type="Thumb",
                                    parent_item=True, parent_art=False,
                                    lazy=True)
                 for i, (label, row) in enumerate(groups)]
        built = art.tiles.window_rows(built, "upcoming", size, GRID_GAP,
                                      pad=chrome.CONTENT_PAD)
        return VScroll(Column(built, pad=(0, chrome.CONTENT_PAD),
                              gap=GRID_GAP, align="stretch"),
                       id="upcoming", flex=1,
                       offset=self.parked_scroll("upcoming"),
                       on_scroll=lambda off, mx: art.scroll.on_scroll(
                           "upcoming", off, mx))
