-- Unit tests for renderer.lua, run against a faked mpv (see fake_mp.lua).
--
-- The renderer holds every piece of state the Python side cannot see --
-- scroll offsets, textbox edits, focus -- and it is reached only through
-- script messages. Both are exercised here through that real boundary:
-- push a scene, drive input, read back what the renderer published.
--
-- Prints "ok N" / "not ok N - why" (TAP-ish); the Python wrapper asserts on
-- the exit status and shows this output on failure.

local here = arg[0]:match("^(.*)/[^/]*$") or "."
package.path = here .. "/?.lua;" .. package.path

local fake = require("fake_mp")
fake.install()

local RENDERER = arg[1]
assert(RENDERER, "usage: test_renderer.lua <path to renderer.lua>")

-- Present on mpv 0.39+, and the renderer reads it at load time to decide
-- whether it may hand VO dragging back (see state.vodrag). Set BEFORE the
-- chunk runs, because that answer is taken once and never revisited.
fake.log.props["input-builtin-dragging"] = true

local chunk = assert(loadfile(RENDERER))
chunk()

-- The renderer only builds a scene once it knows the window size.
fake.observe("osd-dimensions", { w = 1280, h = 720 })

-- ------------------------------------------------------------ harness

local passed, failed = 0, 0
local n = 0

local function ok(cond, name, detail)
    n = n + 1
    if cond then
        passed = passed + 1
        print(string.format("ok %d - %s", n, name))
    else
        failed = failed + 1
        print(string.format("not ok %d - %s%s", n, name,
                            detail and ("\n    # " .. tostring(detail)) or ""))
    end
end

local function eq(got, want, name)
    ok(got == want, name,
       string.format("got %s, want %s", tostring(got), tostring(want)))
end

--- Push a scene of nodes and let the renderer reconcile it.
local function scene(nodes)
    fake.send("mpvtk-scene", fake.token({ nodes = nodes }))
end

--- A vertical scroll container: `h` tall viewport over `ch` of content.
local function vscroll(id, h, ch, extra)
    local node = { id = id, t = "scroll", axis = "y",
                   x = 0, y = 0, w = 400, h = h, cw = 400, ch = ch }
    for k, v in pairs(extra or {}) do node[k] = v end
    return node
end

-- An untouched container has no published entry at all, which means the
-- same thing as being at the top.
local function offset(id) return fake.scroll_prop()[id] or 0 end

--- Page down until the offset stops moving. A page is ~90% of the
--- viewport, so "how many" is geometry the test should not encode.
local function page_to_end(id)
    local prev
    while offset(id) ~= prev do
        prev = offset(id)
        fake.send("mpvtk-scroll", fake.token({ id = id, dir = 1 }))
    end
end

-- =========================================================== follow

-- A follow container is the log viewer: content is appended to the bottom
-- and the user wants to stay there, unless they have scrolled up to read.

scene({ vscroll("logs", 100, 500, { follow = true }) })
eq(offset("logs"), 400, "a follow container opens at the end")

scene({ vscroll("logs", 100, 700, { follow = true }) })
eq(offset("logs"), 600, "it rides the end as content grows")

-- Scroll up: away from the tail, so following must stop.
fake.send("mpvtk-scroll", fake.token({ id = "logs", dir = -1 }))
local parked = offset("logs")
ok(parked < 600, "scrolling up moves off the end",
   "offset " .. tostring(parked))

scene({ vscroll("logs", 100, 900, { follow = true }) })
eq(offset("logs"), parked, "a reader who scrolled up is not yanked down")

-- Back to the bottom: following resumes.
page_to_end("logs")
eq(offset("logs"), 800, "paging down reaches the end")
scene({ vscroll("logs", 100, 1100, { follow = true }) })
eq(offset("logs"), 1000, "returning to the end resumes following")

-- Slack: a fractional content height must not unstick the tail.
scene({ vscroll("logs", 100, 1103, { follow = true }) })
eq(offset("logs"), 1003, "a few px short of the end still counts as the end")

-- Content that fits needs no scrolling at all.
scene({ vscroll("logs", 100, 60, { follow = true }) })
eq(offset("logs"), 0, "content shorter than the viewport sits at zero")

-- A plain container is untouched by any of this.
scene({ vscroll("plain", 100, 500) })
eq(offset("plain"), 0, "a non-follow container still opens at the top")
scene({ vscroll("plain", 100, 900) })
eq(offset("plain"), 0, "and does not follow growth")

-- ------------------------------------------------ follow tells Python

-- The renderer moving the offset by itself is only half the job. Python
-- windowed its virtualized rows against the offset it knew when it BUILT
-- the scene, so a snap performed here invalidates that window. Publishing
-- the property is not enough -- it wakes nobody. Without the event the logs
-- panel opened BLANK: rows 0-57 materialized for offset 0, renderer drawn
-- at the bottom, tail spacer with nothing in it.
--
-- The original tests here asserted the offset was right and passed happily
-- while this was broken: right behaviour, wrong layer.

local function scroll_events()
    local out = {}
    for _, e in ipairs(fake.log.events) do
        if type(e) == "table" and e.t == "scroll" then out[#out + 1] = e end
    end
    return out
end

scene({})                      -- drop any prior state
fake.reset_events()
scene({ vscroll("logs", 100, 500, { follow = true }) })
local evs = scroll_events()
ok(#evs > 0, "opening at the end reported nothing to the app")
if #evs > 0 then
    eq(evs[#evs].id, "logs", "the scroll event names the container")
    eq(evs[#evs].offset, 400, "the event carries the snapped offset")
end

-- Riding the tail as content grows must report too: each snap re-windows.
fake.reset_events()
scene({ vscroll("logs", 100, 900, { follow = true }) })
eq(#scroll_events(), 1, "following growth did not report the new offset")

-- A snap that does not actually move must NOT spam the app: an unchanged
-- offset means Python's window is still valid.
fake.reset_events()
scene({ vscroll("logs", 100, 900, { follow = true }) })
eq(#scroll_events(), 0, "a no-op snap reported anyway")

-- A container that fits needs no scrolling, so nothing to report.
fake.reset_events()
scene({})
scene({ vscroll("small", 100, 60, { follow = true }) })
eq(#scroll_events(), 0, "content shorter than the viewport reported a snap")

-- And a reader who scrolled away is neither moved nor notified.
scene({})
scene({ vscroll("logs", 100, 900, { follow = true }) })
fake.send("mpvtk-scroll", fake.token({ id = "logs", dir = -1 }))
fake.reset_events()
scene({ vscroll("logs", 100, 1300, { follow = true }) })
eq(#scroll_events(), 0, "a parked reader was sent a snap event")

-- ============================================== off0 (restored offset)

-- The browser parks a screen's scroll offsets on its route when you
-- navigate away, and passes them back as `off0` when you return. The
-- renderer applies it, because it is the only side that knows the content
-- height in the frame the offset lands in.

scene({})                      -- drop any prior state
eq(offset("grid"), 0, "state cleared")
scene({ vscroll("grid", 100, 2000, { off0 = 800 }) })
eq(offset("grid"), 800, "a returning container did not open where it was left")

-- Once only. It restores a position; it does not drive one, or the wheel
-- would fight the scene on every frame.
fake.send("mpvtk-scroll", fake.token({ id = "grid", dir = 1 }))
local moved = offset("grid")
ok(moved > 800, "scrolling moved off the restored offset",
   "offset " .. tostring(moved))
scene({ vscroll("grid", 100, 2000, { off0 = 800 }) })
eq(offset("grid"), moved, "off0 yanked the user back on a later frame")

-- Clamped to the content actually present. A library that came back
-- shorter (a filter, a deletion) must not be scrolled past its end, which
-- is the state that renders as a screenful of blank spacers.
scene({})
scene({ vscroll("grid", 100, 300, { off0 = 5000 }) })
eq(offset("grid"), 200, "a restored offset past the end was not clamped")

scene({})
scene({ vscroll("grid", 100, 60, { off0 = 400 }) })
eq(offset("grid"), 0, "content shorter than the viewport is not scrollable")

-- And it has to tell Python, for the same reason `follow` does: the rows
-- were virtualized against offset 0 when the scene was built.
scene({})
fake.reset_events()
scene({ vscroll("grid", 100, 2000, { off0 = 800 }) })
local evs2 = scroll_events()
ok(#evs2 > 0, "restoring an offset reported nothing to the app")
if #evs2 > 0 then
    eq(evs2[#evs2].offset, 800, "the event carries the restored offset")
end

-- A restore to the top is a no-op and must not be announced.
scene({})
fake.reset_events()
scene({ vscroll("grid", 100, 2000, { off0 = 0 }) })
eq(#scroll_events(), 0, "restoring to the top reported a snap")

-- ==================================================== textbox commit

-- The settings screen has 65 rows that were losing the edit unless the
-- user pressed ENTER. blur() now reports the pending text.

-- Stacked, not overlapping: clicking away has to land on a *different*
-- node or the renderer rightly treats it as a click on the focused box.
local function textbox(id, value, row)
    return { id = id, t = "textbox", x = 0, y = (row or 0) * 40,
             w = 200, h = 30, size = 18, text = value or "" }
end

local function type_text(s)
    fake.send("mpvtk-debug", fake.token({ cmd = "text", s = s }))
end

local function click(id)
    fake.send("mpvtk-debug", fake.token({ cmd = "click", id = id }))
end

local function last_event(t)
    local evs = fake.log.events
    for i = #evs, 1, -1 do
        if type(evs[i]) == "table" and evs[i].t == t then return evs[i] end
    end
    return nil
end

scene({ textbox("box", "before", 0), textbox("other", "", 1) })
fake.reset_events()
click("box")
type_text("!")
click("other")           -- blur by clicking away

local commit = last_event("commit")
ok(commit ~= nil, "clicking away from an edited box commits it")
if commit then
    eq(commit.id, "box", "the commit names the box that lost focus")
    eq(commit.value, "before!", "the commit carries the typed value")
end

-- An untouched box must stay silent, or every click across a settings
-- screen would re-submit 65 unchanged values.
scene({ textbox("a", "x", 0), textbox("b", "y", 1) })
fake.reset_events()
click("a")
click("b")
ok(last_event("commit") == nil, "blurring an unedited box commits nothing")

-- ESC reverts, so it must not commit either.
scene({ textbox("c", "keep") })
fake.reset_events()
click("c")
type_text("Z")
fake.key("mpvtk_k_ESC")
ok(last_event("commit") == nil, "ESC reverts rather than committing")

-- ============================================================ IME (#798)

-- mpv >= 0.40 keeps the input method off its window unless input-ime is on,
-- so a focused box turns it on and leaving puts back what was there. The
-- user's own setting is the thing to put back, not a hardcoded "no".
local function ime() return fake.log.props["input-ime"] end

local function fifo() return fake.log.props["input-key-fifo-size"] end
fake.log.props["input-ime"] = false            -- mpv 0.40+, the default
fake.log.props["input-key-fifo-size"] = 7      -- mpv's default
scene({ textbox("i1", "", 0), textbox("i2", "", 1),
        { id = "plain", t = "box", x = 0, y = 200, w = 50, h = 30 } })
for round = 1, 3 do
    click("i1")
    eq(ime(), true, "round " .. round .. ": a focused box turns the IME on")
    eq(fifo(), 256, "round " .. round .. ": and makes room for a whole commit")
    click("i2")                                -- box to box: still typing
    eq(ime(), true, "round " .. round .. ": moving to another box keeps it on")
    click("plain")
    eq(ime(), false, "round " .. round .. ": leaving puts the user's off back")
    eq(fifo(), 7, "round " .. round .. ": and the key queue's size")
end

click("i1")
fake.send("mpvtk-active", "no")                -- off to playback
eq(ime(), false, "going to playback with a box focused turns the IME off")
eq(fifo(), 7, "going to playback puts the key queue back")
fake.send("mpvtk-active", "yes")

fake.log.props["input-ime"] = true             -- the user's own mpv.conf
scene({ textbox("i1", "", 0),
        { id = "plain", t = "box", x = 0, y = 200, w = 50, h = 30 } })
fake.reset_events()
click("i1")
type_text("x")
click("plain")
ok(last_event("commit") ~= nil, "the box was really focused (it committed)")
eq(ime(), true, "a user's own input-ime=yes survives leaving a box")

-- A password: the IME's own window would show what is typed.
fake.log.props["input-ime"] = false
scene({ { id = "pw", t = "textbox", x = 0, y = 0, w = 200, h = 30,
          size = 18, text = "", mask = true },
        { id = "plain", t = "box", x = 0, y = 200, w = 50, h = 30 } })
click("pw")
eq(ime(), false, "a masked box leaves the IME off")
eq(fifo(), 7, "and the key queue alone")
click("plain")

-- mpv < 0.40: no such property, so nothing may be written.
fake.unavailable["input-ime"] = true
fake.log.props["input-ime"] = nil
scene({ textbox("old", "", 0),
        { id = "plain", t = "box", x = 0, y = 200, w = 50, h = 30 } })
click("old")
click("plain")
eq(ime(), nil, "an mpv without input-ime is never told to set it")
eq(fifo(), 7, "nor has its key queue changed")
fake.unavailable["input-ime"] = nil

-- ========================================================= clipboard

-- mpv's clipboard/text is not universal: the x11 backend only arrived in
-- 0.41, so an X11 session under mpv 0.40 answers "property unavailable"
-- both ways. (The default list is win32,mac,wayland,x11,vo -- x11 IS in
-- it. This said otherwise, in a TEST, which is why nothing caught the
-- same error at the three production sites. See renderer.lua's clip_tools
-- for why x11 still does not save a Wayland session.)
-- Copy and paste were pcall'd, and mp.set_property signals failure by
-- RETURNING nil rather than raising -- so both silently did nothing.

-- The `update-clipboard` capability is probed once and cached for the life
-- of the script (like `clip_tools`), so it has to be decided before the
-- first paste below -- not in the #739 block further down, which is where
-- the first version of this set it and got a warm cache instead.
-- `test_renderer_lua.py` runs this file again with the flag set.
if os.getenv("JMS_TEST_NO_CLIP_UPDATE") then
    fake.commands_available = {}         -- an mpv <= 0.41
end

local function subprocess_calls()
    local out = {}
    for _, c in ipairs(fake.log.commands) do
        if type(c) == "table" and c.name == "subprocess" then
            out[#out + 1] = c
        end
    end
    return out
end

-- The fallback follows the session, because a Wayland session usually
-- also answers xclip through XWayland -- a different clipboard.
local WANT_SET, WANT_GET, WANT_PKG
if os.getenv("WAYLAND_DISPLAY") then
    WANT_SET, WANT_GET, WANT_PKG = "wl-copy", "wl-paste", "wl-clipboard"
else
    WANT_SET, WANT_GET, WANT_PKG = "xclip", "xclip", "xclip"
end

local function select_all(id)
    click(id)
    fake.key("mpvtk_k_ctrl_a")
end

-- Working mpv property: nothing external is spawned.
fake.unavailable = {}
fake.log.commands = {}
scene({ textbox("clip1", "copy me") })
select_all("clip1")
fake.key("mpvtk_k_ctrl_c")
eq(fake.log.props["clipboard/text"], "copy me", "ctrl+c uses mpv's clipboard")
eq(#subprocess_calls(), 0, "a working mpv clipboard spawns nothing")

-- Property unavailable: fall back to the desktop's own tool.
fake.unavailable = { ["clipboard/text"] = true }
fake.log.commands = {}
fake.subprocess = function() return { status = 0, stdout = "" } end
scene({ textbox("clip2", "fallback") })
select_all("clip2")
fake.key("mpvtk_k_ctrl_c")
local calls = subprocess_calls()
ok(#calls > 0, "an unavailable clipboard property falls back to a helper")
if #calls > 0 then
    local argv = calls[1].args
    eq(argv[1], "sh", "the copy goes through a shell")
    ok(argv[3] and argv[3]:find(WANT_SET, 1, true) ~= nil,
       "the fallback matches the session", argv[3])
    -- xclip/xsel/wl-copy fork a child that keeps owning the selection, and
    -- mpv makes pipes for the child whether or not we capture them -- the
    -- forked copy inherits those and holds them until the clipboard is
    -- replaced, so an unredirected copy never returns. Measured on 0.40.
    ok(argv[3] and argv[3]:find(">/dev/null", 1, true) ~= nil,
       "the copy's pipes are closed before the tool forks", argv[3])
    eq(calls[1].stdin_data, "fallback", "the text is piped to it")
    eq(calls[1].capture_stdout, false, "copy does not capture stdout")
end

-- Paste, same fallback, reading back.
fake.log.commands = {}
fake.subprocess = function(t)
    if t.args[1] == WANT_GET then return { status = 0, stdout = "pasted" } end
    return { status = -1, stdout = "" }
end
scene({ textbox("clip3", "") })
click("clip3")
fake.key("mpvtk_k_ctrl_v")
local ch = last_event("change")
ok(ch ~= nil and ch.value == "pasted", "ctrl+v falls back to a helper",
   ch and ch.value or "no change event")

-- A copied line ends in a newline -- `get_my_password | xsel -b` -- and a
-- password field that keeps it (as a space, which is what a line break
-- inside the text becomes) fails the login for a reason nobody can see.
-- Line breaks at either end go; one inside still reads as a space.
fake.subprocess = function(t)
    if t.args[1] == WANT_GET then return { status = 0, stdout = "hunter2\r\n" } end
    return { status = -1, stdout = "" }
end
scene({ textbox("clipnl", "") })
click("clipnl")
fake.key("mpvtk_k_ctrl_v")
ch = last_event("change")
eq(ch and ch.value, "hunter2", "a pasted line loses its trailing newline")
fake.subprocess = function(t)
    if t.args[1] == WANT_GET then return { status = 0, stdout = "\nfirst\r\nsecond\n\n" } end
    return { status = -1, stdout = "" }
end
scene({ textbox("clipnl2", "") })
click("clipnl2")
fake.key("mpvtk_k_ctrl_v")
ch = last_event("change")
eq(ch and ch.value, "first second",
   "an inner line break is one space, the ends are trimmed")
fake.subprocess = function(t)
    if t.args[1] == WANT_GET then return { status = 0, stdout = " pass \n" } end
    return { status = -1, stdout = "" }
end
scene({ textbox("clipnl3", "") })
click("clipnl3")
fake.key("mpvtk_k_ctrl_v")
ch = last_event("change")
eq(ch and ch.value, " pass ", "spaces are the user's and are kept")

-- Nothing at all: the user gets told which package to install, rather
-- than a text field that silently ignores ctrl+v.
fake.subprocess = nil       -- every helper fails, as if not installed
fake.reset_events()
scene({ textbox("clip4", "") })
click("clip4")
fake.key("mpvtk_k_ctrl_v")
local warn = last_event("clipboard")
ok(warn ~= nil, "no clipboard at all reports it")
if warn then
    eq(warn.op, "paste", "the report says which operation failed")
    eq(warn.need, WANT_PKG, "it names the package to install")
end

-- Once per session: a nag on every failed paste is worse than silence.
fake.reset_events()
fake.key("mpvtk_k_ctrl_v")
ok(last_event("clipboard") == nil, "the clipboard notice does not repeat")

-- A cut whose copy failed would just destroy the text.
scene({ textbox("clip5", "precious") })
fake.reset_events()
select_all("clip5")
fake.key("mpvtk_k_ctrl_x")
local cut = last_event("change")
ok(cut == nil, "cut keeps the text when the copy could not happen",
   cut and cut.value or "")

-- #739: the property is OUTDATED until the client asks for a refresh.
-- mpv's x11 and wayland backends are the only ones with an `update_data`
-- hook and `--clipboard-monitor` defaults to no, so a read without
-- `update-clipboard` returns the stale value -- empty, for a backend that
-- has never fetched. Measured at our mpv pin on an X11 session: with text
-- on the clipboard the property read empty before the command and correct
-- after. So paste fell through to the CLI helpers on *every* Linux paste,
-- and the Flatpak ships none of them -- which is the whole bug report.
--
-- **Two mutually exclusive sessions, because the capability probe is
-- cached for the life of the script** (as `clip_tools` is). One process
-- cannot see both answers, so `test_renderer_lua.py` runs this file again
-- with JMS_TEST_NO_CLIP_UPDATE set -- the same trick it already uses to
-- pin an X11 and a Wayland session.
fake.reset_events()
fake.unavailable = {}
fake.log.commands = {}
fake.clipboard_needs_update = true

if os.getenv("JMS_TEST_NO_CLIP_UPDATE") then
    -- mpv <= 0.41 has no `update-clipboard`; it is master-only. And
    -- `mp.command_native` does not raise for a command mpv lacks -- it
    -- returns nil and mpv logs "Command 'update-clipboard' not found." at
    -- ERROR level. So the probe has to be a probe: issuing it anyway would
    -- put an error line in the log on every paste, on a supported version.
    fake.log.props["clipboard/text"] = "unreachable"
    -- The READ path invokes the tool directly; only copy goes through a
    -- shell (for the pipe). Same shape as the fallback paste test above.
    fake.subprocess = function(t)
        if t.args and t.args[1] == WANT_GET then
            return { status = 0, stdout = "via helper" }
        end
        return { status = -1, stdout = "" }
    end
    scene({ textbox("clip739", "") })
    click("clip739")
    fake.key("mpvtk_k_ctrl_v")
    local issued = false
    for _, c in ipairs(fake.log.commands) do
        if type(c) == "table" and c[1] == "update-clipboard" then
            issued = true
        end
    end
    ok(not issued, "an mpv without the command is not asked for it")
    local chb = last_event("change")
    ok(chb ~= nil and chb.value == "via helper",
       "and paste still reaches the desktop helper",
       chb and chb.value or "no change event")
else
    fake.subprocess = nil        -- no helper installed, like the Flatpak
    fake.log.props["clipboard/text"] = "from the clipboard"
    scene({ textbox("clip739", "") })
    click("clip739")
    fake.key("mpvtk_k_ctrl_v")
    local ch739 = last_event("change")
    ok(ch739 ~= nil and ch739.value == "from the clipboard",
       "ctrl+v refreshes mpv's clipboard before reading it (#739)",
       ch739 and ch739.value or "no change event")

    -- And the refresh must stay BOUNDED. Measured against a clipboard owner
    -- that is alive and does not answer (a SIGSTOPped xclip still holding
    -- the selection): the wait burns the WHOLE timeout -- 10ms, 50ms and
    -- 200ms timeouts blocked 10.1, 50.1 and 200.1ms. A healthy clipboard
    -- returns in 0.2ms, so the number is a ceiling on a wedged owner and
    -- not a budget for a working one.
    local upd739
    for _, c in ipairs(fake.log.commands) do
        if type(c) == "table" and c[1] == "update-clipboard" then
            upd739 = c
        end
    end
    ok(upd739 ~= nil, "the refresh was actually issued")
    if upd739 then
        ok(type(upd739[3]) == "number" and upd739[3] > 0 and upd739[3] <= 50,
           "the refresh is bounded, or a wedged owner stalls the UI",
           tostring(upd739[3]))
    end
end

fake.reset_clipboard()

fake.unavailable = {}
fake.subprocess = nil

-- =========================================================== wheel

-- The wheel drives on_wheel with scale 1 -- a discrete notch, the trackball
-- case. Default (continuous) scrolling moves the stored offset by a flat
-- pixel step and lets the DISPLAY snap; snapped_scrolling steps whole detents.

-- ------------------------------------------------- a page claiming the wheel

-- The epub reader has no scroll container -- its whole content is one
-- bitmap -- so a notch there means "turn the page", which it asks for by
-- claiming WHEEL_UP/WHEEL_DOWN like any other key. Two things to pin: that
-- the claim is answered at all (nothing else would deliver it), and that a
-- hi-res device does not fly through the book, since a trackpad sends
-- fractions of a notch several times per gesture.

local function key_events()
    local out = {}
    for _, e in ipairs(fake.log.events) do
        if type(e) == "table" and e.t == "key" then out[#out + 1] = e end
    end
    return out
end

scene({})
fake.mouse(400, 300)
fake.send("mpvtk-keys", fake.token({ keys = { "WHEEL_UP", "WHEEL_DOWN" } }))
fake.reset_events()
fake.key("wheel_down", { scale = 1 })
eq(#key_events(), 1, "a claimed wheel notch was not delivered")
eq((key_events()[1] or {}).key, "WHEEL_DOWN", "the wrong key was sent")

fake.reset_events()
fake.key("wheel_down", { scale = 0.3 })
fake.key("wheel_down", { scale = 0.3 })
eq(#key_events(), 0, "a fraction of a notch turned a page")
fake.key("wheel_down", { scale = 0.5 })
eq(#key_events(), 1, "accumulated fractions never made a notch")

fake.reset_events()
fake.key("wheel_up", { scale = 1 })
eq((key_events()[1] or {}).key, "WHEEL_UP", "scrolling up did not go back")

-- With no claim it must fall through to the ordinary scroll path, or every
-- other screen loses its wheel.
fake.send("mpvtk-keys", fake.token({ keys = {} }))
fake.reset_events()
fake.key("wheel_down", { scale = 1 })
eq(#key_events(), 0, "the wheel was still claimed after the claim was dropped")

-- #871's wheel half (the press halves are with the other #871 cases): the
-- wheel too reads the pointer from mpv, or it scrolls the container the
-- pointer WAS over.
do
    scene({ vscroll("left", 100, 500, { w = 150 }),
            vscroll("right", 100, 500, { x = 200, w = 150 }) })
    fake.fire_timers()                              -- drawn: geometry
    fake.mouse(50, 40)                              -- observed: the left
    fake.log.props["mouse-pos"] = { x = 250, y = 40, hover = true }
    fake.reset_events()
    fake.key("wheel_down", { scale = 1 })
    fake.log.props["mouse-pos"] = nil
    for _ = 1, 10 do fake.advance(0.1); fake.fire_timers() end
    ok(offset("right") > 0 and offset("left") == 0,
       "#871: the wheel scrolled where the pointer was",
       "left " .. tostring(offset("left")) .. ", right "
       .. tostring(offset("right")))
end

-- --------------------------------------------- the comic page's wheel

-- A picture takes the wheel next: it is not a container, so scroll_at finds
-- nothing over it. What is pinned here is the interlock at the end of a
-- page, which has to hold off a fling (a dozen notches arrive before the
-- next page and its clamp do) without latching.

local function vpan_events()
    local out = {}
    for _, e in ipairs(fake.log.events) do
        if type(e) == "table" and e.t == "vpan" then out[#out + 1] = e end
    end
    return out
end

-- A page that FITS the window, which is Fit Page: no pan range at all, so
-- every notch is at the end of the page.
local function fitted_page()
    fake.log.props["video-pan-x"] = 0
    fake.log.props["video-pan-y"] = 0
    fake.send("mpvtk-vpan", fake.token({
        on = true, unitx = 1280, unity = 720, step = 120,
        minx = 0, maxx = 0, miny = 0, maxy = 0,
    }))
end

scene({})
fake.mouse(400, 300)
fitted_page()
fake.reset_events()
fake.key("wheel_down", { scale = 1 })
eq(#vpan_events(), 1, "a notch at the bottom did not ask for the next page")
fake.key("wheel_down", { scale = 1 })
fake.key("wheel_down", { scale = 1 })
eq(#vpan_events(), 1, "a fling past the bottom turned several pages")

-- A fresh clamp is what a page arriving looks like, and it is what releases
-- the interlock. In Fit Page the clamp is identical page to page, which is
-- why the app puts the page number in it -- without that there is no
-- message here at all and the wheel turns exactly one page, ever.
fitted_page()
fake.reset_events()
fake.key("wheel_down", { scale = 1 })
eq(#vpan_events(), 1, "a new clamp did not release the end-of-page interlock")

-- Reversing must re-ask even with no new clamp: the LAST page never gets
-- one (there is nothing to turn to), and in Fit Page it has no pan range
-- either, so an interlock that ignored the direction left the wheel dead in
-- both directions at the end of a comic.
fake.reset_events()
fake.key("wheel_down", { scale = 1 })
eq(#vpan_events(), 0, "the interlock did not hold for a repeated notch")
fake.key("wheel_up", { scale = 1 })
eq(#vpan_events(), 1, "scrolling back off the end of a comic was dead")
eq((vpan_events()[1] or {}).edge, "top", "the wrong edge was reported")

-- A page with somewhere to go scrolls instead of turning, and any movement
-- clears the interlock.
fake.log.props["video-pan-x"] = 0
fake.log.props["video-pan-y"] = 0
fake.send("mpvtk-vpan", fake.token({
    on = true, unitx = 1280, unity = 2000, step = 120,
    minx = 0, maxx = 0, miny = -0.4, maxy = 0.4,
}))
fake.reset_events()
fake.key("wheel_down", { scale = 1 })
eq(#vpan_events(), 0, "a page with room to scroll asked for a turn")
ok(fake.log.props["video-pan-y"] < 0, "the page did not scroll")

fake.send("mpvtk-vpan", fake.token({ on = false }))

local function wheel(id, steps, dir)
    fake.send("mpvtk-debug", fake.token({
        cmd = "wheel", id = id, dir = dir or 1, steps = steps or 1,
        axis = "y" }))
end

-- Continuous mode: an equal-row grid scrolls by a SUB-row step, not a whole
-- row per notch -- this is what stops a trackball overshooting.
scene({ vscroll("grid", 100, 1000, { snap = 240, bar = true }) })
wheel("grid", 1)
eq(offset("grid"), 80, "one notch scrolls a sub-row pixel step, not a row")

-- Least-common-denominator: the step is rounded so a whole number of notches
-- spans exactly one row (240 / round(240/80) = 80), consistently.
scene({ vscroll("grid2", 100, 1000, { snap = 240, bar = true }) })
wheel("grid2", 3)
eq(offset("grid2"), 240, "three notches land exactly one row down")
wheel("grid2", 3)
eq(offset("grid2"), 480, "and the next three land the next row -- same cadence")

-- A row the raw step does not divide is made consistent by rounding the detent
-- count DOWN (floor): 200 / floor(200/80)=2 -> a 100px step, 2 notches/row --
-- not the 3 tiny notches round() would have given. WHEEL_STEP is a floor on
-- granularity, so the step only grows.
scene({ vscroll("grid3", 100, 1000, { snap = 200, bar = true }) })
wheel("grid3", 1)
eq(offset("grid3"), 100, "the step grows to divide the row, never shrinks")
wheel("grid3", 1)
eq(offset("grid3"), 200, "two notches still span exactly one row")

-- A plain (non-snapping) container keeps the flat pixel step.
scene({ vscroll("plainw", 100, 1000) })
wheel("plainw", 1)
eq(offset("plainw"), 80, "a non-snapping container scrolls the flat step")

-- The pixel step is configurable (scroll_wheel_pixels): 120px over a 240 row
-- is 2 notches/row.
fake.send("mpvtk-wheel", fake.token({ px = 120 }))
scene({ vscroll("grid4", 100, 1000, { snap = 240, bar = true }) })
wheel("grid4", 1)
eq(offset("grid4"), 120, "the wheel step follows scroll_wheel_pixels")
fake.send("mpvtk-wheel", fake.token({ px = 80 }))

-- snapped_scrolling: each notch jumps a whole row, the old stepped behavior.
fake.send("mpvtk-wheel", fake.token({ snapped = true }))
scene({ vscroll("grid5", 100, 1000, { snap = 240, bar = true }) })
wheel("grid5", 1)
eq(offset("grid5"), 240, "snapped_scrolling steps a whole row per notch")

-- ...and on the home page's uneven breakpoints, one notch = one section.
scene({ vscroll("home", 100, 1000, { snaps = { 0, 130, 400, 640 } }) })
wheel("home", 1)
eq(offset("home"), 130, "snapped_scrolling steps one breakpoint on the home page")
fake.send("mpvtk-wheel", fake.token({ snapped = false }))

-- ================================================ absolute scroll + slide

-- The carousel page buttons aim at an exact offset (Python owns the tile
-- pitch, so it owns the alignment), optionally easing into it.

local function hscroll(id, w, cw, extra)
    local node = { id = id, t = "scroll", axis = "x",
                   x = 0, y = 0, w = w, h = 200, cw = cw, ch = 200 }
    for k, v in pairs(extra or {}) do node[k] = v end
    return node
end

scene({ hscroll("row", 500, 3000) })
fake.send("mpvtk-scroll", fake.token({ id = "row", to = 880 }))
eq(offset("row"), 880, "an absolute scroll lands exactly on the target")

fake.send("mpvtk-scroll", fake.token({ id = "row", to = 99999 }))
eq(offset("row"), 2500, "an absolute scroll past the end clamps")

-- A slide reports its DESTINATION straight away, before it has moved a
-- pixel. Everything downstream wants where the row is going: virtualization
-- builds the arriving window, and a page button held down chains whole pages
-- instead of re-deriving one from a half-finished slide.
scene({ hscroll("row2", 500, 3000) })
fake.send("mpvtk-scroll", fake.token({ id = "row2", to = 1000, ms = 200 }))
eq(offset("row2"), 1000, "a slide publishes its destination immediately")

-- ...and it converges there once the clock runs out.
fake.advance(1.0)
fake.fire_timers()
eq(offset("row2"), 1000, "a slide settles on its target")

-- User input beats an animation in flight: the row stops where the wheel
-- put it, and the published offset stops claiming the old destination.
scene({ hscroll("row3", 500, 3000) })
fake.send("mpvtk-scroll", fake.token({ id = "row3", to = 2000, ms = 200 }))
eq(offset("row3"), 2000, "slide armed")
fake.send("mpvtk-scroll", fake.token({ id = "row3", dir = -1 }))
ok(offset("row3") < 2000, "a direct scroll cancels the slide",
   string.format("offset stayed at %s", tostring(offset("row3"))))
local after_cancel = offset("row3")
fake.advance(1.0)
fake.fire_timers()
eq(offset("row3"), after_cancel, "the cancelled slide does not resume")

-- ========================================== mouse back button

-- The thumb button is Back, and it must stay Back by *being* ESC rather
-- than by reimplementing it: ESC's ladder (scrub -> popup -> menu ->
-- modal -> HUD, then Python for "one page off the nav stack") is spread
-- across bindings that come and go with what is on screen, and a second
-- copy of it would go stale on the first layer anyone adds.
--
-- What this cannot test is the scoping, because the fake cannot model
-- mpv's section stack: mbtn_back lives in the mpvtk_mouse group, which
-- is disabled while video plays, so mpv's own MBTN_BACK (playlist-prev)
-- survives mid-playback.
fake.log.commands = {}
fake.key("mbtn_back")
local sent_esc = false
for _, c in ipairs(fake.log.commands) do
    if type(c) == "table" and c[1] == "keypress" and c[2] == "ESC" then
        sent_esc = true
    end
end
ok(sent_esc, "the mouse back button presses ESC")

-- Its pair has no key to press: nothing in mpv or the app means
-- "forward", so it is an event and the app decides what history it has.
-- Windowless like `nav`, not addressed to whatever the pointer is over.
fake.reset_events()
fake.key("mbtn_forward")
local fwd = 0
for _, e in ipairs(fake.log.events) do
    if type(e) == "table" and e.t == "forward" then fwd = fwd + 1 end
end
eq(fwd, 1, "the mouse forward button sends one forward event")

-- A multimedia keyboard's browser Back/Forward keys mean the same thing.
fake.log.commands = {}
fake.key("go_back")
sent_esc = false
for _, c in ipairs(fake.log.commands) do
    if type(c) == "table" and c[1] == "keypress" and c[2] == "ESC" then
        sent_esc = true
    end
end
ok(sent_esc, "the keyboard's Back key presses ESC")

fake.reset_events()
fake.key("go_forward")
fwd = 0
for _, e in ipairs(fake.log.events) do
    if type(e) == "table" and e.t == "forward" then fwd = fwd + 1 end
end
eq(fwd, 1, "the keyboard's Forward key sends one forward event")

-- ...but NOT in the shape the mouse buttons use. Their action sits on the
-- down half because a mouse button's plain handler fires on release; a key's
-- fires on a bare press as well as on key-down, and Windows delivers these
-- keys as WM_APPCOMMAND, which mpv feeds as a bare press with no down at all
-- (w32_common.c handle_appcommand). A down-only handler is dead there.
eq(fake.log.keybinds_up["go_back"], nil,
   "the keyboard's Back acts only on key-down, which Windows never sends")
eq(fake.log.keybinds_up["go_forward"], nil,
   "the keyboard's Forward acts only on key-down, which Windows never sends")

-- ========================================== client-side title bar

-- `wdrag` marks a node that stands in for a title bar, on a window the
-- desktop drew none for. Both gestures are handled HERE rather than sent
-- to Python as events: `begin-vo-dragging` means "the button the user is
-- holding is now moving the window", so it has to be issued during the
-- press, and a round trip is not a gesture mpv will still accept.
local function titlebar(extra)
    local node = { id = "csd-bar", t = "rect", x = 0, y = 0, w = 400, h = 60 }
    for k, v in pairs(extra or {}) do node[k] = v end
    return node
end

local function commanded(name)
    for _, c in ipairs(fake.log.commands) do
        if type(c) == "table" and c[1] == name then return true end
    end
    return false
end

scene({ titlebar({ wdrag = true }) })
fake.mouse(200, 30)
fake.log.commands = {}
fake.key("mbtn_left")
ok(commanded("begin-vo-dragging"), "pressing the title bar drags the window")

-- Double-clicking a title bar maximizes it, everywhere.
fake.log.props["window-maximized"] = false
fake.key("mbtn_left_dbl")
eq(fake.log.props["window-maximized"], true,
   "double-clicking the title bar maximizes the window")
fake.key("mbtn_left_dbl")
eq(fake.log.props["window-maximized"], false,
   "and again restores it")

-- A bar that is also a button stays a button. The window controls sitting
-- ON the bar are separate, higher nodes, and node_at prefers them -- so
-- without this, every button in the top bar would drag the window instead
-- of doing its job.
scene({ titlebar({ wdrag = true, click = true }) })
fake.mouse(200, 30)
fake.log.commands = {}
fake.reset_events()
fake.key("mbtn_left")
ok(not commanded("begin-vo-dragging"),
   "a clickable node on the title bar does not drag the window")

-- An ordinary bar is not a title bar. `wdrag` is set only while the UI is
-- standing in for one, so a window WITH a title bar must not get a second,
-- worse one that ignores snapping and edge tiling.
scene({ titlebar({}) })
fake.mouse(200, 30)
fake.log.commands = {}
fake.key("mbtn_left")
ok(not commanded("begin-vo-dragging"),
   "a plain bar does not drag the window")
fake.log.props["window-maximized"] = false
fake.key("mbtn_left_dbl")
eq(fake.log.props["window-maximized"], false,
   "and double-clicking it does not maximize")

-- mpv refuses EVERY VO drag while the pointer is inside an input section
-- that was enabled without `allow-vo-dragging`, and a section's mouse area
-- covers the whole screen unless one is set. Our three sections set none,
-- so without the flag begin-vo-dragging above succeeds and moves nothing --
-- which is exactly how it shipped, and is invisible from inside the
-- renderer. These pin the flag onto every section that can be on screen.
for _, section in ipairs({ "mpvtk_mouse", "mpvtk_wheel", "mpvtk_thumb" }) do
    eq(fake.log.section_flags[section], "allow-vo-dragging",
       section .. " is enabled with allow-vo-dragging")
end

-- ...and the other half of that trade: the flag also re-arms mpv's OWN
-- dragging, which starts a window move from a press-and-move anywhere and
-- swallows the click. Over a UI that means dragging a scrollbar moves the
-- window, so it is off for as long as the UI owns the pointer.
eq(fake.log.props["input-builtin-dragging"], false,
   "mpv's built-in dragging is off while the UI is up")
fake.send("mpvtk-active", "no")
eq(fake.log.props["input-builtin-dragging"], true,
   "and is given back for playback, where it is mpv's own behaviour")
fake.send("mpvtk-active", "yes")
eq(fake.log.props["input-builtin-dragging"], false,
   "and taken away again when the UI comes back")

-- ========================================== client-side resize grip

-- `wsize` marks the corner. mpv has no "begin resizing" command outside
-- Wayland's own edge zone, so the renderer resizes the window the one way a
-- client always can: by writing `geometry`, which every VO honours as a
-- resize command.
local function grip(extra)
    local node = { id = "csd-grip", t = "rect", x = 378, y = 578,
                   w = 22, h = 22, wsize = "se" }
    for k, v in pairs(extra or {}) do node[k] = v end
    return node
end

local function geometry()
    return fake.log.props["geometry"]
end

fake.log.props["osd-width"] = 400
fake.log.props["osd-height"] = 600
fake.log.props["window-maximized"] = false
fake.log.props["fullscreen"] = false
fake.log.props["geometry"] = nil

scene({ grip() })
fake.mouse(390, 590)
fake.send("mpvtk-debug", fake.token({ cmd = "down", x = 390, y = 590 }))
fake.advance(1)
fake.mouse(490, 640)
eq(geometry(), "500x650",
   "dragging the grip resizes the window to the pointer plus the grab")

-- The pointer is OUTSIDE the window for most of a grow -- the corner only
-- catches up once the window has grown -- so hover goes false on the first
-- pixel of the drag. Those events still carry live coordinates, because the
-- held button keeps the pointer grabbed, and ignoring them stalls the whole
-- gesture: no resize, so the pointer never comes back inside, so no resize.
-- (Measured against a real mpv: this is what made the grip do nothing.)
fake.advance(1)
fake.observe("mouse-pos", { x = 600, y = 700, hover = false })
eq(geometry(), "610x710",
   "a resize keeps tracking the pointer once it leaves the window")

-- A floor, and the same one player_window uses -- a window dragged down to
-- nothing is one the app would then refuse to reopen at that size.
fake.advance(1)
fake.mouse(10, 10)
eq(geometry(), "320x240", "the window cannot be dragged below 320x240")

-- The release writes the final size unthrottled: the pacing above is there
-- so a fast drag does not queue dozens of resize commands, and it can drop
-- the last few pixels -- which are the ones the user actually chose.
fake.mouse(500, 500)
fake.send("mpvtk-debug", fake.token({ cmd = "up", x = 500, y = 500 }))
eq(geometry(), "510x510", "releasing writes the size the drag ended on")
fake.advance(1)
fake.mouse(700, 700)
eq(geometry(), "510x510", "and moving after the release resizes nothing")

-- The grip outranks a scrollbar gutter it shares a corner with. bar_at has
-- no z-order and a page scroller's gutter runs the full height of the window
-- at its right edge, straight through the drawn dots -- so without this the
-- one visible resize affordance page-scrolls the list instead.
scene({
    { id = "page", t = "scroll", axis = "y", x = 0, y = 0, w = 400, h = 600,
      cw = 400, ch = 4000, bar = true },
    grip(),
})
fake.log.props["geometry"] = nil
fake.mouse(390, 590)
fake.send("mpvtk-debug", fake.token({ cmd = "down", x = 390, y = 590 }))
fake.advance(1)
fake.mouse(440, 640)
eq(geometry(), "450x650", "the scrollbar gutter swallowed the resize grip")
fake.send("mpvtk-debug", fake.token({ cmd = "up", x = 440, y = 640 }))

-- Maximized, the geometry write would silently un-maximize the window
-- instead of resizing it, which is not what dragging a corner asks for.
-- (The grip is not drawn there either; this is the second lock.)
fake.log.props["window-maximized"] = true
local geo_before = geometry()
fake.mouse(390, 590)
fake.send("mpvtk-debug", fake.token({ cmd = "down", x = 390, y = 590 }))
fake.advance(1)
fake.mouse(600, 600)
eq(geometry(), geo_before, "a maximized window is not resized by the grip")
fake.log.props["window-maximized"] = false
fake.send("mpvtk-debug", fake.token({ cmd = "up", x = 600, y = 600 }))

-- ============================== the MENU key and mpvtk-focus

-- Two gestures that name a destination rather than a direction, and the
-- only two ways the 10ft user reaches things the pointer gets for free:
-- a tile's context menu (right-click) and the search box (a click).

local function navkey(k) fake.key("mpvtk_nav_" .. k) end

local function tile(id, x, y, extra)
    local node = { id = id, t = "rect", x = x, y = y, w = 100, h = 80,
                   click = true }
    for k, v in pairs(extra or {}) do node[k] = v end
    return node
end

-- MENU opens the context menu of the FOCUSED node. Anchored below the
-- node rather than over it: the menu is about that tile.
scene({ tile("t1", 0, 0, { ctx = true }), tile("t2", 200, 0, { ctx = true }) })
navkey("DOWN")                 -- engage nav mode, focus lands on a tile
navkey("RIGHT")                -- ...move it somewhere deterministic
fake.reset_events()
navkey("MENU")
local ctx = last_event("context")
ok(ctx ~= nil, "MENU opens a context menu")
if ctx then
    ok(ctx.y >= 80, "the menu opens below the node, not over it",
       "y = " .. tostring(ctx.y))
end

-- A node with no context menu is a no-op, exactly as right-clicking one
-- is -- not a menu belonging to some other node.
scene({ tile("plain", 0, 0) })
navkey("DOWN")
fake.reset_events()
navkey("MENU")
ok(last_event("context") == nil, "MENU on a node with no menu does nothing")

-- Focus by id: what a remote's search button asks for. A textbox takes
-- the keyboard too, or "focus the search box" would leave the user
-- unable to type in it.
scene({ tile("t1", 0, 0), textbox("nav-search", "") })
fake.send("mpvtk-focus", fake.token({ id = "nav-search" }))
type_text("hi")
local ch = last_event("change")
ok(ch ~= nil and ch.id == "nav-search",
   "focusing the search box lets the user type into it")

-- No id: "whatever the next scene nominates". Parked, because the page a
-- navigation lands on is a spinner first and the button it is asking for
-- does not exist yet.
scene({ tile("t1", 0, 0) })
navkey("DOWN")                          -- nav mode on
fake.send("mpvtk-focus", fake.token({}))
scene({ tile("spinner", 0, 0) })        -- still loading: nothing to focus
fake.reset_events()
scene({ tile("other", 0, 0), tile("play", 0, 100, { af = true, ctx = true }) })
navkey("MENU")
local af = last_event("context")
ok(af ~= nil and af.id == "play",
   "a parked autofocus lands on the page's own default when it arrives",
   af and af.id or "nothing focused")

-- The page being LEFT must not answer it. navigate() sends the request
-- while the outgoing scene is still up, and that scene often nominates a
-- node of its own (a detail page's Play button) -- which would swallow
-- the request and leave the arriving page with nothing focused.
scene({ tile("leaving", 0, 0, { af = true, ctx = true }),
        tile("other", 0, 100, { ctx = true }) })
-- Focus by id rather than by arrow keys: where a spatial move lands
-- depends on the nav_rect the previous test left behind, and this test
-- is about the `af` node, not about direction picking.
fake.send("mpvtk-focus", fake.token({ id = "other" }))
fake.send("mpvtk-focus", fake.token({}))
fake.reset_events()
navkey("MENU")
local stayed = last_event("context")
ok(stayed ~= nil and stayed.id ~= "leaving",
   "the page being left does not answer an autofocus request",
   stayed and stayed.id or "nothing focused")
-- ...and the request is still live for the page that arrives.
scene({ tile("arrived", 0, 0, { ctx = true }),
        tile("play", 0, 100, { af = true, ctx = true }) })
fake.reset_events()
navkey("MENU")
local landed = last_event("context")
ok(landed ~= nil and landed.id == "play",
   "it lands on the arriving page instead",
   landed and landed.id or "nothing focused")

-- ...but the user steering outranks it: an arrow key before the page
-- lands cancels the request, or focus would be yanked away mid-move.
-- The nodes the user is moving between survive the push, or this would
-- prove nothing but "a vanished focus is dropped".
local moving = { tile("top", 0, 0, { ctx = true }),
                 tile("below", 0, 100, { ctx = true }) }
scene(moving)
navkey("DOWN")
fake.send("mpvtk-focus", fake.token({}))
navkey("DOWN")                          -- the user moves focus themselves
scene({ moving[1], moving[2],
        tile("play", 0, 200, { af = true, ctx = true }) })
fake.reset_events()
navkey("MENU")
local kept = last_event("context")
ok(kept ~= nil and kept.id ~= "play",
   "an arrow key cancels a parked autofocus",
   kept and kept.id or "nothing focused")

-- ================================ hover enter/leave (hev)

-- The play chip on a tile is drawn by PYTHON, so the renderer has to say
-- which tile the pointer is on. Only nodes carrying `hev` are reported --
-- a row of cast members should not cost a scene rebuild per face crossed.

local function point(x, y)
    fake.observe("mouse-pos", { x = x, y = y, hover = true })
end

local function hover_events()
    local out = {}
    for _, e in ipairs(fake.log.events) do
        if type(e) == "table" and (e.t == "hover" or e.t == "hover_end") then
            out[#out + 1] = e.t .. ":" .. tostring(e.id)
        end
    end
    return table.concat(out, " ")
end

scene({ tile("tile-a", 0, 0, { hev = true }),
        tile("tile-b", 200, 0, { hev = true }),
        tile("plain", 400, 0) })
point(1000, 600)                       -- start clear of everything
fake.reset_events()
point(50, 40)
eq(hover_events(), "hover:tile-a", "entering a tile reports it")

fake.reset_events()
point(250, 40)
-- ENTER BEFORE LEAVE. The app draws from the id it is entering, and a leave
-- that arrived first would describe a state already over: it would blank the
-- control that had just been asked for.
eq(hover_events(), "hover:tile-b hover_end:tile-a",
   "crossing tiles reports the arrival before the departure")

fake.reset_events()
point(450, 40)
eq(hover_events(), "hover_end:tile-b",
   "a tile that does not opt in reports nothing but the departure")

-- The chip sits INSIDE its tile and is its own node, so reaching it is
-- leaving the tile. Both are reported; the app resolves them to one tile.
scene({ tile("tile-a", 0, 0, { hev = true }),
        { id = "tile-a-play", t = "rect", x = 30, y = 20, w = 40, h = 40,
          click = true, hev = true } })
point(5, 5)
fake.reset_events()
point(50, 40)
eq(hover_events(), "hover:tile-a-play hover_end:tile-a",
   "moving onto the control over a tile reports it before the tile's leave")

fake.reset_events()
point(1000, 600)
eq(hover_events(), "hover_end:tile-a-play", "leaving the window reports it")

-- A node that goes away mid-hover has to be reported too: the app is
-- holding a control open for it and will never hear otherwise.
point(50, 40)
fake.reset_events()
scene({})
eq(hover_events(), "hover_end:tile-a-play",
   "a hovered node leaving the scene reported no departure")

-- ================= a hover mpv lost, and one it never had (#700)
--
-- mpv sets `mouse-pos.hover` only from MOUSE_ENTER / MOUSE_LEAVE and ignores
-- every X11 crossing whose mode is not NotifyNormal, so a WM that grabs the
-- pointer, maximizes the window under it and ungrabs -- Cinnamon's title-bar
-- double click -- strands the flag at false with the pointer in the middle of
-- the window. That cost the whole UI its mouse: no hover ring, and every
-- click hit-tested at -1,-1.
--
-- An in-window position with hover=false is AMBIGUOUS, and the renderer
-- resolves it by what follows rather than by guessing (see the observer).
-- These are the three rules that has to satisfy.

local function mouse_state()
    fake.reset_events()
    fake.send("mpvtk-debug", fake.token({ cmd = "state" }))
    return (last_event("debug_state") or {}).mouse or {}
end

--- Let the leave grace expire with nothing else arriving.
local function idle_out()
    fake.advance(0.3)
    fake.fire_timers()
end

-- **The pointer is believed, with no leave needed first.** An enter can be
-- lost on its own -- a renderer that loads while the pointer is outside, a
-- crossing eaten by a grab -- and then there is no leave to have seen.
scene({ tile("tile-a", 0, 0, { hev = true }) })
point(300, 300)                      -- somewhere else, and clear of the tile
fake.reset_events()
fake.observe("mouse-pos", { x = 50, y = 40, hover = false })
eq(hover_events(), "hover:tile-a",
   "an in-window pointer was ignored because mpv said hover=false")
eq(mouse_state().hover, true, "the stranded hover flag was not corrected")

-- ...and it keeps being believed. The flag stays stranded for the rest of the
-- session, so EVERY event after it is hover=false too; correcting one must
-- not look like a crossing, or the UI alternates between hovering and
-- leaving one motion apart.
for _, xy in ipairs({ { 55, 42 }, { 60, 44 }, { 65, 46 } }) do
    fake.observe("mouse-pos", { x = xy[1], y = xy[2], hover = false })
end
eq(mouse_state().hover, true, "a stranded hover flag was only corrected once")

-- The click that used to go nowhere: it hit-tests state.mouse, the same as
-- the ring, so it is asserted separately.
fake.reset_events()
fake.key("mbtn_left")        -- press...
fake.key_up("mbtn_left")     -- ...and release
ok(last_event("click") ~= nil and last_event("click").id == "tile-a",
   "a click at a stranded-hover position hit nothing")

-- **And the pointer is allowed to STOP.** The grace timer alone could never
-- do this: in the stranded state mouse-pos fires only while the pointer
-- moves, so a pointer coming to rest went dead 0.2s later and every click
-- after that hit-tested at -1,-1 -- each element lighting up for about half
-- a second and then dying, which is what #700's reporter saw from the first
-- attempt. The second contradicting sample repairs mpv's own flag instead.
local function repairs()
    local n = 0
    for _, c in ipairs(fake.log.commands) do
        if c[1] == "keypress" and c[2] == "MOUSE_ENTER" then n = n + 1 end
    end
    return n
end

scene({ tile("tile-a", 0, 0, { hev = true }) })
point(300, 300)
fake.log.commands = {}
fake.observe("mouse-pos", { x = 50, y = 40, hover = false })
eq(repairs(), 0, "one ambiguous sample was enough to repair mpv")
fake.observe("mouse-pos", { x = 55, y = 42, hover = false })
eq(repairs(), 1, "a second contradicting sample did not repair the flag")
idle_out()                        -- the pointer parks: nothing more arrives
eq(mouse_state().hover, true,
   "a repaired hover did not survive the pointer coming to rest")
eq(mouse_state().x, 55, "a repaired hover forgot where the pointer was")
fake.reset_events()
fake.key("mbtn_left"); fake.key_up("mbtn_left")
ok(last_event("click") ~= nil and last_event("click").id == "tile-a",
   "a click from a PARKED pointer went nowhere")

-- Once repaired, mpv answers hover itself and nothing else is synthesized.
fake.log.commands = {}
for _, xy in ipairs({ { 60, 44 }, { 65, 46 }, { 70, 48 } }) do
    fake.observe("mouse-pos", { x = xy[1], y = xy[2], hover = true })
end
eq(repairs(), 0, "a hover mpv had already given back was repaired again")

-- **A held button withdraws the evidence.** X keeps delivering motion to us
-- from outside the window while a button is down, so a moved in-window
-- sample stops meaning the pointer is here -- and repairing then would
-- strand hover TRUE with the pointer somewhere else entirely.
point(50, 40)
fake.key("mbtn_left")             -- and NOT released
fake.log.commands = {}
fake.observe("mouse-pos", { x = 55, y = 42, hover = false })
fake.observe("mouse-pos", { x = 60, y = 44, hover = false })
eq(repairs(), 0, "mpv was repaired from under a held button")
fake.key_up("mbtn_left")

-- Touch and pen emulate the mouse and end a contact without a MOUSE_LEAVE,
-- so their samples are not evidence either. A build too old to have the
-- properties reports nothing, which must not read as "in contact".
point(50, 40)
fake.log.props["touch-pos/count"] = 1
fake.log.commands = {}
fake.observe("mouse-pos", { x = 55, y = 42, hover = false })
fake.observe("mouse-pos", { x = 60, y = 44, hover = false })
eq(repairs(), 0, "a touch contact was taken for the pointer")
fake.log.props["touch-pos/count"] = nil

-- An mpv that rejects the command is asked exactly once, and the provisional
-- grace goes on being the fallback it always was.
point(50, 40)
fake.no_command["keypress"] = true
fake.log.commands = {}
for _, xy in ipairs({ { 55, 42 }, { 60, 44 }, { 65, 46 }, { 70, 48 } }) do
    fake.observe("mouse-pos", { x = xy[1], y = xy[2], hover = false })
end
eq(repairs(), 1, "an mpv without the repair was asked more than once")
idle_out()
eq(mouse_state().hover, false,
   "the grace fallback stopped working once the repair was refused")
fake.no_command["keypress"] = nil

-- **A real leave still lands** -- which is what the playback HUD's auto-hide
-- is built on. It usually arrives carrying a MOVED position: mpv clears the
-- flag when the LeaveNotify is fed but commits a motion's position when the
-- command is dequeued, drains the queue per iteration and reports the
-- property once per drain, so an ordinary flick out of the window is ONE
-- event holding the last in-window position and hover=false. Measured at 27
-- of 30 crossings on a real mpv. Nothing follows it, and that is the tell.
point(50, 40)
fake.reset_events()
fake.observe("mouse-pos", { x = 60, y = 45, hover = false })
idle_out()
eq(hover_events(), "hover_end:tile-a", "a real leave never landed")
local m = mouse_state()
ok(m.hover == false and m.x == -1,
   "a leave that stopped reporting was not committed",
   string.format("hover=%s x=%s", tostring(m.hover), tostring(m.x)))

-- The same from the middle of the window, which is what a fast exit reports.
point(50, 40)
fake.observe("mouse-pos", { x = 640, y = 360, hover = false })
idle_out()
eq(mouse_state().hover, false,
   "a leave reporting a position mid-window was not committed")

-- An unchanged position is not motion at all: nothing to be ambiguous about,
-- so that leave is taken at once rather than after the grace.
point(50, 40)
fake.observe("mouse-pos", { x = 50, y = 40, hover = false })
eq(mouse_state().hover, false, "an unmoved leave waited for the grace")

-- Out of the window, likewise. The position only moves at all out there
-- while a button is held (X keeps delivering to the grab), and believing it
-- would light up controls under a pointer somewhere else entirely.
point(50, 40)
fake.observe("mouse-pos", { x = 1400, y = 900, hover = false })
eq(mouse_state().hover, false, "an out-of-window position was taken as a hover")

-- **A gesture is never interrupted by a leave.** A spurious one mid-drag is
-- where believing it costs the most: the scroll stops following the pointer
-- and does not resume, with the button still held.
scene({ vscroll("body", 400, 4000, { bar = true }) })
fake.advance(0.1)
fake.fire_timers()
local bar = ((function()
    fake.reset_events()
    fake.send("mpvtk-debug", fake.token({ cmd = "state" }))
    return (last_event("debug_state") or {}).bars or {}
end)())["body"]
ok(bar ~= nil, "fixture: the scroll container drew no scrollbar")
if bar then
    fake.mouse(bar.x + 2, bar.thumb_y + 2)
    fake.send("mpvtk-debug",
              fake.token({ cmd = "down", x = bar.x + 2, y = bar.thumb_y + 2 }))
    local before = offset("body")
    -- BELOW the window, which is where this actually happens: drag a
    -- scrollbar past the bottom edge and the pointer is genuinely outside,
    -- so hover goes false with the button still held. The gesture owns the
    -- pointer and must keep being fed -- the in-window half needs no rule of
    -- its own, since a moved in-window position is believed anyway.
    fake.observe("mouse-pos", { x = bar.x + 2, y = 900, hover = false })
    ok(offset("body") > before,
       "a leave mid-drag stopped the scrollbar following the pointer")
    fake.send("mpvtk-debug", fake.token({ cmd = "up", x = bar.x + 2,
                                          y = 900 }))
end
point(50, 40)


-- ===================================================== scroll snapping
--
-- Scrolling glides. It quantizes to row boundaries only when the frames a
-- gesture asks for cost more than the time between them -- or when the user
-- (or an external mpv) forces it on. Neither half is sufficient alone, and
-- both of those are tested below, because each is a rule this replaced: a
-- rate threshold snapped a brisk flick on a machine that draws in 3ms, and
-- snapping unconditionally (what came before that) charged everyone for a
-- mitigation almost nobody needed.
--
-- fake.set_draw_cost is what makes any of it testable. The renderer times
-- its own frames, so "this machine is slow" is a number a test can state
-- rather than a symptom it has to imitate.
--
-- Two observables, deliberately different things:
--   * where the offset SETTLES. During a gesture the stored offset stays
--     continuous and only the drawing is quantized, so the visible
--     consequence is at the end: a gesture that outran the renderer is
--     released onto the detent it was already showing, and one that did not
--     is left exactly where the pixels put it.
--   * how many frames were PAINTED. The cadence comes from the same
--     measurement, so an expensive scene draws the same gesture in fewer.

-- Row height. The wheel step is quantized to divide a row evenly (see
-- on_wheel: n = floor(250/80) = 3, step = 83.33), so EVERY THIRD NOTCH lands
-- on a boundary with nothing snapping at all. There is no row height that
-- avoids this -- the quantization is the point of it -- so the assertions
-- below do not lean on where the offset happens to land. They read what was
-- painted.
local SNAP = 250

--- A snapping container with a marker image inside it.
---
--- The marker is what makes the DRAWN offset observable, and observing it is
--- the whole business here: during a gesture the stored offset stays
--- continuous by design and only the drawing is quantized, so a suite that
--- watches `user-data/mpvtk/scroll` is watching the one number this feature
--- does not change. (Measured: with the offset as the only observable, both
--- "quantize always" and "quantize never" passed the entire suite.)
---
--- It is taller than any offset under test, so it is always on screen, and
--- `overlay-add` reports the source pixel it started copying from -- which is
--- exactly the scroll offset the renderer drew. See drawn_offset.
local MARK_W, MARK_H = 40, 400000

local function snapper(id, ch)
    return { { id = id, t = "scroll", axis = "y", x = 0, y = 0,
               w = 400, h = 300, cw = 400, ch = ch or 3000,
               snap = SNAP, snap_off = 0 },
             { id = id .. "-mark", t = "img", sc = id, src = "/" .. id,
               x = 0, y = 0, w = MARK_W, h = MARK_H,
               iw = MARK_W, ih = MARK_H } }
end

--- The offset the renderer last PAINTED for a container, in pixels.
---
--- overlay-add is (slot, x, y, src, byte-offset, fmt, w, h, stride). The
--- marker starts at content y=0 and the viewport at screen y=0, so the piece
--- painted always begins `drawn offset` rows down the source bitmap, and the
--- byte offset is that times the stride.
local function drawn_offset(id)
    local found
    for _, c in ipairs(fake.log.commands) do
        if c[1] == "overlay-add" and c[5] == "/" .. id then
            found = tonumber(c[6]) / tonumber(c[10])
        end
    end
    return found
end

--- Did the renderer paint this container at `want`?
---
--- Within a pixel, because a bitmap is copied from whole source pixels:
--- draw_image floors, so a stored offset of 833.33 is painted at 834. That
--- rounding is the difference between "glides" and "steps by 250" by a
--- factor of 250, so a pixel of slack costs the assertion nothing.
local function painted_at(id, want)
    local got = drawn_offset(id)
    return got ~= nil and math.abs(got - want) < 1.5
end

--- Was the last painted frame aligned to a row boundary?
local function drawn_on_row(id)
    local off = drawn_offset(id)
    if off == nil then return nil end
    return math.abs(off - math.floor(off / SNAP + 0.5) * SNAP) < 0.5
end

--- Is the stored offset sitting on a row boundary? Used only where the
--- question really is about the stored offset: where a gesture RELEASED.
local function on_row(id)
    local off = offset(id)
    return math.abs(off - math.floor(off / SNAP + 0.5) * SNAP) < 0.5
end

--- Let every pending timer come due: the gesture release, and the frame it
--- is meant to outlive.
local function settle()
    fake.advance(1.0)
    fake.fire_timers()
end

--- `n` wheel notches `gap` apart, painting after every second one.
---
--- Painting DURING the gesture is the point: the renderer has no idea what
--- a frame costs until it has drawn one, and a still frame is cheaper than
--- a scrolling one (at rest every overlay re-issue is skipped), so a
--- gesture is judged on its own first frames rather than on an estimate
--- from before it began.
---
--- Every second notch rather than every one because that is the shape mpv
--- delivers: the script cannot take an event while it is inside a frame, so
--- what arrives during one is handed over together afterwards. Painting on
--- every notch would charge the whole draw to the gap between two events
--- and make the gesture look slower than the wheel actually is.
local function fling(n, gap)
    for i = 1, n do
        fake.advance(gap)
        fake.key("wheel_down")
        if i % 2 == 0 then fake.fire_timers() end
    end
end

--- A fresh container over a settled renderer: no inherited offset, no
--- latched gesture, and -- because the cost estimate is smoothed rather
--- than reset -- no memory of how expensive the last scenario was.
local function fresh(id, cost, ch)
    fake.set_draw_cost(0)
    settle()
    for _ = 1, 8 do
        scene(snapper(id, ch))
        fake.advance(0.2)
        fake.fire_timers()
    end
    fake.mouse(10, 10)
    fake.advance(5.0)
    fake.set_draw_cost(cost or 0)
end

-- A fling on a renderer that keeps up glides. This is the case the rate
-- rule got wrong: the wheel here is going as fast as any fling, and that on
-- its own is not a reason to make anyone's scrolling step.
--
-- Asserted on the PAINTED frame, mid-gesture, before any release: what the
-- user sees is the claim, and it is the only form of it that can fail for
-- the right reason.
fresh("quick", 0)
fling(10, 0.02)
ok(drawn_offset("quick") > 0, "a fling on a fast renderer scrolls")
ok(painted_at("quick", offset("quick")),
   "a fling paints where the wheel put it when frames keep up",
   string.format("painted %s, wheel left it at %s",
                 tostring(drawn_offset("quick")), tostring(offset("quick"))))
settle()
ok(not on_row("quick"), "and it is left there when the gesture ends",
   string.format("offset %s was pulled to a row boundary",
                 tostring(offset("quick"))))

-- The same fling where a frame costs 50ms cannot have one per notch, and
-- quantizing is what buys the frames back.
fresh("dear", 0.05)
fling(10, 0.02)
ok(drawn_offset("dear") > 0, "a fling on a slow renderer still scrolls")
ok(drawn_on_row("dear"),
   "a slow renderer paints on a row boundary while the fling is live",
   string.format("painted %s, which is not on one",
                 tostring(drawn_offset("dear"))))
ok(drawn_offset("dear") ~= offset("dear"),
   "quantizing moved the stored offset instead of just the picture",
   "the scroller itself must stay continuous; only the drawing snaps")
settle()
ok(on_row("dear"), "and the gesture releases onto the detent it was showing",
   string.format("offset %s is not on one", tostring(offset("dear"))))

-- ...and cost alone is not a reason either. The same 50ms frames, asked for
-- one a second, are latency rather than stutter: each notch gets a whole
-- second of budget and there is nothing to save.
fresh("dear-slow", 0.05)
fling(4, 1.0)
settle()
ok(offset("dear-slow") > 0, "a slow scroll on a slow renderer scrolls")
ok(not on_row("dear-slow"),
   "an expensive frame asked for once a second still glides",
   string.format("offset %s snapped", tostring(offset("dear-slow"))))

-- The test is per gesture, so a fling that ends hands scrolling back: the
-- next unhurried notch must not be dragged to a boundary by the last one.
fresh("again", 0.05)
fling(10, 0.02)
settle()
ok(on_row("again"), "the fling landed aligned")
fake.advance(1.0)
fake.key("wheel_down")
settle()
ok(not on_row("again"), "scrolling is free again once the fling ends",
   string.format("offset %s snapped", tostring(offset("again"))))

-- And the estimate lets go as readily as it latches: the same fast fling
-- over the same container, once the frames are cheap again, glides.
fake.set_draw_cost(0)
for _ = 1, 8 do
    scene(snapper("again"))
    fake.advance(0.2)
    fake.fire_timers()
end
fake.advance(5.0)
local before_cheap = offset("again")
fling(10, 0.02)
settle()
ok(offset("again") > before_cheap, "the cheap fling scrolled")
ok(not on_row("again"), "a scene that got cheap again stops snapping",
   string.format("offset %s snapped", tostring(offset("again"))))

-- A container with no snap declared has nothing to quantize to, and a
-- fling over it must not wedge anything.
fake.set_draw_cost(0)
settle()
scene({ vscroll("plainfling", 300, 3000) })
fake.mouse(10, 10)
fake.advance(5.0)
fake.set_draw_cost(0.05)
fling(10, 0.02)
settle()
ok(offset("plainfling") > 0, "a fling over an unsnapped container scrolls",
   string.format("offset stayed at %s", tostring(offset("plainfling"))))

-- force_scroll_snapping (and external mpv) quantize the DRAWING at any
-- cost and any rate. The stored offset still glides -- the setting changes
-- what is painted, not where the scroller is -- so a slow scroll under it
-- is left off the boundary exactly as it is without.
fake.send("mpvtk-wheel", fake.token({ force_snap = true }))
fresh("forced", 0)
fling(4, 1.0)
ok(offset("forced") > 0, "forced snapping still scrolls")
ok(drawn_on_row("forced"), "forced snapping paints on a row boundary",
   string.format("painted %s, which is not on one",
                 tostring(drawn_offset("forced"))))
ok(not on_row("forced"), "forced snapping does not move the scroller",
   string.format("offset %s was pulled to a boundary",
                 tostring(offset("forced"))))
fake.send("mpvtk-wheel", fake.token({ force_snap = false }))
-- ...and turning it back off paints freely again on the same container.
fresh("unforced", 0)
fling(4, 1.0)
ok(painted_at("unforced", offset("unforced")),
   "clearing force_snap left the drawing quantized",
   string.format("painted %s, wheel left it at %s",
                 tostring(drawn_offset("unforced")),
                 tostring(offset("unforced"))))

-- ================================================= duration-aware cadence
--
-- The other half of the same measurement. Frames are scheduled at what one
-- costs, not at a rate picked for the worst machine: a gesture over an
-- expensive scene is painted fewer times, which is what leaves the script
-- room to take the events still arriving (mpv drops them -- "too many
-- queued events" -- when it does not).

--- Frames painted while scrolling for `span` seconds of clock.
---
--- The pump is finer than any cadence under test, so what is counted is
--- how often the renderer chose to draw and not how often it was asked.
local SPAN, DEAR = 1.0, 0.05

local function frames_for(id, cost)
    -- Content far taller than the gesture can exhaust: a scroller that
    -- reaches the bottom stops asking to be drawn, and the count would
    -- become "how long the container is" instead of "how often it drew".
    fresh(id, cost, 200000)
    local t0, drawn = fake.clock(), fake.log.draws
    while fake.clock() - t0 < SPAN do
        fake.advance(0.005)
        fake.key("wheel_down")
        fake.fire_timers()
    end
    return fake.log.draws - drawn
end

local quick_frames = frames_for("pace-quick", 0)
local dear_frames = frames_for("pace-dear", DEAR)
ok(quick_frames > 0, "a cheap scene paints while scrolling")
ok(dear_frames > 0, "an expensive scene still paints while scrolling",
   "a fling over it painted nothing at all")

-- There used to be a `dear_frames < quick_frames` assertion here. It could
-- not fail: the fake's osd:update advances its own clock by draw_cost, so a
-- 50ms frame arithmetically cannot fit as many draws into a fixed span as a
-- 0ms one, whatever the renderer decides. It passed with pacing removed
-- entirely. What follows is the invariant that actually distinguishes them:
-- drawing never takes more than its declared share of the clock. Scheduling
-- frames one rcost apart would satisfy "fewer than a cheap scene" too, and
-- leave the script no room to take the wheel events still coming.
ok(dear_frames * DEAR <= SPAN * 0.7,
   "drawing leaves the clock room for the events still arriving",
   string.format("%d frames x %.0fms fills %.0f%% of a %.0fms gesture",
                 dear_frames, DEAR * 1000,
                 dear_frames * DEAR / SPAN * 100, SPAN * 1000))

-- The cost that removing the external-mpv override rests on. Out of process
-- an image is a file mpv opens and mmaps rather than an address in this
-- process, so the expensive part of a scrolling frame is the overlay
-- re-issues -- and the claim is that those happen INSIDE the timed region,
-- so an external mpv is measured to be slow rather than assumed to be.
--
-- Here the osd update is free and only overlay-add costs anything. If the
-- measurement stopped before flush_overlays, this scene would read as cheap
-- and glide.
fresh("mmap", 0)
fake.set_overlay_cost(0.05)
fling(10, 0.02)
ok(drawn_on_row("mmap"),
   "an expensive overlay-add is not counted as part of a frame",
   string.format("painted %s, which is not on a row boundary",
                 tostring(drawn_offset("mmap"))))
fake.set_overlay_cost(0)

-- ================================================== overlay slot order
--
-- mpv composites overlay bitmaps in ascending slot order, so slot order IS
-- stacking order for anything that overlaps. Two things have to hold at
-- once, and they pull against each other:
--
--   * correctness -- a bitmap drawn over another (the hover play chip over
--     its row's artwork) must hold a HIGHER slot than the one it covers;
--   * cheapness -- getting there must not re-issue every other overlay on
--     the page. renumber_overlays is the fallback that does, and it is
--     visible as the whole page flickering.
--
-- The trap is that the two are only in tension once something has left a
-- LOW slot behind, which on a library page is constant: every row that
-- scrolls out of view frees one. A chip taking the lowest free slot then
-- lands under the very row it is drawn on.

--- Full-width artwork rows, `n` of them, optionally with a chip drawn on
--- one and optionally missing the first (scrolled out of view).
---
--- A row keeps its id when a chip lands on it. That is an assumption about
--- the Python side, and it was false: the Stack that floats the chip renamed
--- the row under it, because a node with no id of its own is keyed by its
--- path. So everything below measured a case the app never sent -- the cheap
--- one. tests/test_tile_play_chip.py is what holds the id still.
local function strip_page(opts)
    opts = opts or {}
    local nodes = {}
    for r = (opts.drop_first and 2 or 1), 5 do
        nodes[#nodes + 1] = { id = "strip" .. r, t = "img",
                              src = "/strip" .. r, x = 0, y = (r - 1) * 140,
                              w = 1200, h = 130, iw = 1200, ih = 130 }
    end
    if opts.chip then
        nodes[#nodes + 1] = { id = "chip", t = "img", src = "/chip",
                              x = 60, y = (opts.chip - 1) * 140 + 40,
                              w = 64, h = 64, iw = 64, ih = 64 }
    end
    return nodes
end

--- Paint a scene and report the overlay traffic it cost.
local function paint(nodes)
    local before = #fake.log.commands
    scene(nodes)
    fake.advance(1.0)
    fake.fire_timers()
    local adds, removes = 0, 0
    for i = before + 1, #fake.log.commands do
        local c = fake.log.commands[i]
        if c[1] == "overlay-add" then adds = adds + 1
        elseif c[1] == "overlay-remove" then removes = removes + 1 end
    end
    return adds, removes
end

--- The slot an overlay src was last issued to. Slot is argument 2 and the
--- source is argument 5 of overlay-add (x, y, src, offset, ...).
local function slot_of(src)
    local found
    for _, c in ipairs(fake.log.commands) do
        if c[1] == "overlay-add" and c[5] == src then
            found = tonumber(c[2])
        end
    end
    return found
end

scene({})                       -- drop every prior overlay
paint(strip_page())
local freed_adds = paint(strip_page({ drop_first = true }))
eq(freed_adds, 0, "a row leaving the page re-issued the others")

local chip_adds = paint(strip_page({ drop_first = true, chip = 4 }))
eq(chip_adds, 1, "showing the hover chip re-issued more than the chip")
ok(slot_of("/chip") > slot_of("/strip4"),
   "the chip is composited above the row it is drawn on",
   string.format("chip is slot %s, its row is slot %s",
                 tostring(slot_of("/chip")), tostring(slot_of("/strip4"))))

-- Moving the pointer between rows is one departure and one arrival, and
-- must stay that cheap however many times it happens.
paint(strip_page({ drop_first = true }))
local moved_adds = paint(strip_page({ drop_first = true, chip = 2 }))
eq(moved_adds, 1, "hovering a second row re-issued more than the chip")
ok(slot_of("/chip") > slot_of("/strip2"),
   "the chip stays above the row after moving to another",
   string.format("chip is slot %s, its row is slot %s",
                 tostring(slot_of("/chip")), tostring(slot_of("/strip2"))))

-- ============================================== fractional image crops

-- Independent flooring of the near/far edges can turn 271 source pixels
-- into a 272-pixel overlay: floor(432.99999999999994 + 271) - floor(...).
-- Test the commands sent to mpv for both file and same-process memory
-- sources. A real memory overlay would copy past the allocation (#800).
do
    local near_edge = 432.99999999999994
    for _, src in ipairs({ "/fractional-artwork", "&1048576" }) do
        for _, axis in ipairs({ "x", "y" }) do
            -- Move away and back so the bounds also hold after re-issues.
            for _, position in ipairs({ near_edge, 433, near_edge }) do
                scene({})
                local node = { id = "fractional-artwork", t = "img", src = src,
                               x = 16, y = 16, w = 271, h = 271,
                               iw = 271, ih = 271 }
                node[axis] = position
                local before = #fake.log.commands
                local adds = paint({ node })
                eq(adds, 1, "fractional " .. axis .. " crop paints " .. src)
                for i = before + 1, #fake.log.commands do
                    local c = fake.log.commands[i]
                    if c[1] == "overlay-add" then
                        local offset = tonumber(c[6])
                        if src:sub(1, 1) == "&" then
                            offset = tonumber(c[5]:sub(2)) - tonumber(src:sub(2))
                        end
                        local width, height, stride = tonumber(c[8]),
                            tonumber(c[9]), tonumber(c[10])
                        local sy = math.floor(offset / stride)
                        local sx = (offset - sy * stride) / 4
                        ok(sx >= 0 and sy >= 0 and sx + width <= node.iw
                           and sy + height <= node.ih,
                           "fractional " .. axis .. " crop stays inside " .. src,
                           string.format("crop (%d, %d) %dx%d, source %dx%d",
                               sx, sy, width, height, node.iw, node.ih))
                    end
                end
            end
        end
    end
end

-- ========================================================= disabled

-- A disabled control is on screen and inert: no click, no spatial-nav
-- focus. It still ABSORBS the pointer -- the press must stop there rather
-- than reaching whatever it happens to sit over, which is why node_at
-- keeps returning it and each consumer drops it instead.

local function btn(id, row, extra)
    local node = { id = id, t = "rect", x = 0, y = (row or 0) * 40,
                   w = 200, h = 30, click = true }
    for k, v in pairs(extra or {}) do node[k] = v end
    return node
end

scene({ btn("live", 0), btn("dead", 1, { dis = true }) })
fake.reset_events()
click("dead")
ok(last_event("click") == nil, "a disabled node does not fire its click")
click("live")
local fired = last_event("click")
ok(fired ~= nil and fired.id == "live",
   "an enabled node beside it still fires")

-- Underneath, not beside: the disabled node covers the live one exactly.
scene({ btn("under", 0), btn("over", 0, { dis = true }) })
fake.reset_events()
click("over")
ok(last_event("click") == nil,
   "a disabled node absorbs the click instead of passing it down")

-- Spatial nav must skip it, or a remote lands focus on something that
-- cannot be activated and the ring appears to get stuck.
scene({ btn("first", 0), btn("skipme", 1, { dis = true }), btn("last", 2) })
fake.send("mpvtk-debug", fake.token({ cmd = "nav", id = "first" }))
fake.send("mpvtk-debug", fake.token({ cmd = "nav", dir = "down" }))
fake.reset_events()
fake.send("mpvtk-debug", fake.token({ cmd = "nav", action = "enter" }))
local navd = last_event("click")
ok(navd ~= nil and navd.id == "last",
   "arrowing down steps over the disabled node",
   navd and navd.id or "nothing activated")

-- A disabled textbox takes no focus either, so typing cannot reach it.
scene({ textbox("ro", "keep"), btn("elsewhere", 2) })
scene({ { id = "ro", t = "textbox", x = 0, y = 0, w = 200, h = 30,
          size = 18, text = "keep", dis = true }, btn("elsewhere", 2) })
fake.reset_events()
click("ro")
type_text("Z")
click("elsewhere")
ok(last_event("commit") == nil, "a disabled textbox cannot be edited")

-- A disabled control that mutes itself in Python carries ONLY `dis` -- no
-- click, no hover, no tip. node_at has to keep returning it anyway, or the
-- press it is supposed to swallow reaches whatever it sits over. Over the
-- playback HUD that is bare video, where a click toggles pause.
scene({ { id = "card", t = "rect", x = 0, y = 0, w = 400, h = 200,
          click = true },
        { id = "muted", t = "rect", x = 50, y = 50, w = 120, h = 40,
          dis = true } })
fake.reset_events()
fake.send("mpvtk-debug", fake.token({ cmd = "click", x = 100, y = 70 }))
eq(last_event("click"), nil,
   "a press on a self-muted disabled control fell through to the node "
   .. "underneath")

-- ================================================ thumb-button sections

-- The thumb buttons are the browser's Back/Forward, but over a FILM they
-- are whatever the user has under them -- mpv's playlist-prev/next, or the
-- shim's own chapter nav. So they are declared in their own key-binding
-- section, which a summoned playback HUD leaves disabled: an accidental
-- thumb press must not take the player away, and there was no reason for
-- the HUD to own a second way to dismiss itself when ESC already does.
ok(fake.log.sections["mpvtk_thumb"] ~= nil,
   "the thumb buttons have no section of their own to decline")
ok((fake.log.sections["mpvtk_thumb"] or {})["mbtn_back"]
   and (fake.log.sections["mpvtk_thumb"] or {})["mbtn_forward"],
   "the thumb buttons are not in mpvtk_thumb")
-- The keyboard's pair rides the same section, for the same reason: over a
-- film they are the user's to bind.
ok((fake.log.sections["mpvtk_thumb"] or {})["go_back"]
   and (fake.log.sections["mpvtk_thumb"] or {})["go_forward"],
   "the keyboard's Back/Forward keys are not in mpvtk_thumb")
ok(not (fake.log.sections["mpvtk_mouse"] or {})["mbtn_back"],
   "mbtn_back is still in the group the HUD keeps enabled")
ok(not (fake.log.sections["mpvtk_mouse"] or {})["mbtn_forward"],
   "mbtn_forward is still in the group the HUD keeps enabled")

-- set_key_bindings DEFINES a section; it does not enable it. Browse owns
-- these from the moment the renderer loads.
eq(fake.log.enabled["mpvtk_thumb"], true,
   "the thumb section was never enabled at load")

-- ...and it has to come back afterwards. Two paths reach browse WITHOUT a
-- mpvtk-active transition -- startup (state.active begins true) and browse
-- resuming from a summoned HUD (phud_summon set active itself) -- so a
-- section the HUD disabled would otherwise stay disabled for the session,
-- and mouse Back would do nothing in the library.
fake.send("mpvtk-hud", "no")
fake.send("mpvtk-active", "yes")            -- the no-op transition
eq(fake.log.enabled["mpvtk_thumb"], true,
   "an already-active mpvtk-active left the thumb section disabled")

fake.send("mpvtk-hud", "yes", fake.token({ hide = 4, mode = "hover" }))
-- (hud_pointer is defined further down; this block runs before it)
fake.observe("mouse-pos", { x = 600, y = 300, hover = true })
fake.observe("mouse-pos", { x = 600, y = 310, hover = true })  -- summons
eq(fake.log.enabled["mpvtk_thumb"], false,
   "a summoned HUD did not decline the thumb buttons")
fake.send("mpvtk-active", "yes")            -- browse resumes from the HUD
eq(fake.log.enabled["mpvtk_thumb"], true,
   "browse came back from a summoned HUD with mouse Back still dead")

-- The nav keys take the SAME no-op transition, and were the other half of
-- it. ui_suspend drops them for playback (the arrows are mpv's seek keys
-- there) and only ui_resume puts them back -- which is below the early
-- return. A summoned HUD calls ui_resume(no_nav) itself, correctly leaving
-- them off, and then browse resumed without ever binding them again: no
-- arrow, ENTER or TAB navigation in the library for the rest of the
-- session, from the first video played.
ok(fake.log.keybinds["mpvtk_nav_UP"] ~= nil,
   "browse came back from a summoned HUD with arrow navigation dead")
ok(fake.log.keybinds["mpvtk_nav_ENTER"] ~= nil,
   "browse came back from a summoned HUD with ENTER dead")
fake.send("mpvtk-hud", "no")

-- L21: SyncPlay's player section enabled in the library lands on top of
-- ours. `mpvtk-reassert` raises the nav keys and the wheel back above it,
-- in browse only.
local function raised(name)
    for _, r in ipairs(fake.log.raised) do
        if r == name then return true end
    end
    return false
end
fake.send("mpvtk-active", "yes")
fake.log.raised = {}
fake.send("mpvtk-reassert")
ok(raised("mpvtk_nav_RIGHT"), "L21: reassert left the arrows under the player's section")
ok(raised("mpvtk_wheel"), "L21: reassert left the wheel under the player's section")
fake.send("mpvtk-hud", "yes", fake.token({ hide = 4, mode = "hover" }))
fake.observe("mouse-pos", { x = 600, y = 300, hover = true })
fake.observe("mouse-pos", { x = 600, y = 310, hover = true })  -- summons
fake.log.raised = {}
fake.send("mpvtk-reassert")
eq(#fake.log.raised, 0, "L21: reassert took keys back over playback")
fake.send("mpvtk-active", "yes")
fake.send("mpvtk-hud", "no")

-- ================================================== the wheel over the HUD

-- Same trade as the thumb buttons, one layer further in. Browse takes the
-- wheel outright; a summoned playback HUD has nothing on its bar that
-- scrolls, so holding the section there answers every notch with nothing
-- while the user's own `WHEEL_UP add volume 5` sits behind it, unreachable
-- for as long as the controls are up (#711). It takes the wheel BACK for
-- the things it draws that do scroll -- a track picker, the gear menu, the
-- Playback Info panel -- which is what makes this a release rather than a
-- removal.

eq(fake.log.enabled["mpvtk_wheel"], true,
   "browse does not have the wheel")

fake.send("mpvtk-hud", "yes", fake.token({ hide = 4, mode = "hover" }))
fake.observe("mouse-pos", { x = 600, y = 300, hover = true })
fake.observe("mouse-pos", { x = 600, y = 310, hover = true })  -- summons
scene({ { id = "hud-bar", t = "rect", x = 0, y = 640, w = 1280, h = 80 } })
fake.advance(0.1)
fake.fire_timers()
eq(fake.log.enabled["mpvtk_wheel"], false,
   "a summoned HUD kept the wheel, so the user's own binding is dead "
   .. "for as long as the bar is up")

-- A track picker is the case the release must not break: its popup is the
-- one thing on the bar with more rows than it can show.
scene({ { id = "hud-bar", t = "rect", x = 0, y = 640, w = 1280, h = 80 },
        { id = "dd", t = "dropdown", x = 500, y = 300, w = 200, h = 30,
          size = 18, items = { "One", "Two", "Three" }, sel = 0 } })
fake.advance(0.1)
fake.fire_timers()
eq(fake.log.enabled["mpvtk_wheel"], false,
   "a picker that is merely ON the bar took the wheel back")
click("dd")                      -- open it
fake.advance(0.1)
fake.fire_timers()
eq(fake.log.enabled["mpvtk_wheel"], true,
   "an open track picker cannot be scrolled")

-- ...and it goes again when the popup does. Closed by dropping the node
-- from the scene, because reconcile is what clears `dd_open` and a click
-- elsewhere would also move the pointer.
scene({ { id = "hud-bar", t = "rect", x = 0, y = 640, w = 1280, h = 80 } })
fake.advance(0.1)
fake.fire_timers()
eq(fake.log.enabled["mpvtk_wheel"], false,
   "the wheel stayed claimed after the picker closed")

-- A MENU is not a claimant, and this is the assertion that says why the
-- predicate lists on_wheel's consumers rather than everything that looks
-- interactive. menu_geometry sizes itself to `#items`, so every row of a
-- gear or context menu is on screen and a notch there can never spend
-- itself -- holding the wheel for one would be #711 again with a different
-- overlay on top.
scene({ { id = "hud-bar", t = "rect", x = 0, y = 640, w = 1280, h = 80 },
        { id = "hud-menu", t = "menu", x = 900, y = 400, w = 250, rh = 30,
          size = 16, items = { "Playback Info", "Subtitles" } } })
fake.advance(0.1)
fake.fire_timers()
eq(fake.log.enabled["mpvtk_wheel"], false,
   "an open gear menu took the wheel it has no way to spend")

-- Nor is a modal, by itself. The Playback Info panel is a Dialog whose BODY
-- is a VScroll (hud.py `hud-info-scroll`); the scroller is the claimant and
-- the dialog is where it happens to live, which is why a short panel with
-- nothing to scroll leaves the wheel alone.
scene({ { id = "hud-bar", t = "rect", x = 0, y = 640, w = 1280, h = 80 },
        { id = "dlg", t = "layer", kind = "modal", mod = true,
          x = 340, y = 200, w = 600, h = 320 } })
fake.advance(0.1)
fake.fire_timers()
eq(fake.log.enabled["mpvtk_wheel"], false,
   "a dialog with nothing to scroll took the wheel")

scene({ { id = "hud-bar", t = "rect", x = 0, y = 640, w = 1280, h = 80 },
        { id = "dlg", t = "layer", kind = "modal", mod = true,
          x = 340, y = 200, w = 600, h = 320 },
        vscroll("hud-info-scroll", 200, 900, { mod = true }) })
fake.advance(0.1)
fake.fire_timers()
eq(fake.log.enabled["mpvtk_wheel"], true,
   "the Playback Info panel's own body cannot be scrolled")

-- ...and only its OWN body. A scroller on the page behind an open dialog is
-- not a claimant, because scroll_at will not hand it the notch either --
-- the dialog owns the wheel while it is up, and a section enabled over a
-- target the hit test refuses is a notch that dies in the gap between them.
scene({ { id = "hud-bar", t = "rect", x = 0, y = 640, w = 1280, h = 80 },
        vscroll("behind", 200, 900),
        { id = "dlg", t = "layer", kind = "modal", mod = true,
          x = 340, y = 200, w = 600, h = 320 } })
fake.advance(0.1)
fake.fire_timers()
eq(fake.log.enabled["mpvtk_wheel"], false,
   "a scroller behind an open dialog claimed the wheel for it")

-- ...and a bare scroll container is enough on its own, which is what keeps
-- the next list somebody puts on the bar from arriving dead.
scene({ { id = "hud-bar", t = "rect", x = 0, y = 640, w = 1280, h = 80 },
        vscroll("hud-list", 200, 900) })
fake.advance(0.1)
fake.fire_timers()
eq(fake.log.enabled["mpvtk_wheel"], true,
   "a scroller drawn straight onto the HUD cannot be scrolled")

-- One that FITS is not one of those. The question is scroll_at's --
-- `scroll_max > 0` -- and not "is there a scroller", because layout.py
-- reserves a scrollbar for any view that has one rather than for one that
-- overflows (see the gutter block above).
scene({ { id = "hud-bar", t = "rect", x = 0, y = 640, w = 1280, h = 80 },
        vscroll("hud-fits", 600, 400) })
fake.advance(0.1)
fake.fire_timers()
eq(fake.log.enabled["mpvtk_wheel"], false,
   "a scroller with nothing to scroll took the wheel anyway")

-- A page's wheel CLAIM is the one input change with no frame behind it: the
-- keys arrive over a bar that is already drawn, so nothing is invalidated
-- and the render that would otherwise carry the decision never comes. No
-- fire_timers between the claim and the assertion, deliberately -- that is
-- the whole property.
fake.send("mpvtk-keys", fake.token({ keys = { "WHEEL_UP", "WHEEL_DOWN" } }))
eq(fake.log.enabled["mpvtk_wheel"], true,
   "a wheel claim waited for a frame that was never going to come")
fake.send("mpvtk-keys", fake.token({ keys = {} }))
eq(fake.log.enabled["mpvtk_wheel"], false,
   "the wheel stayed claimed after the page dropped it")

-- And browse gets it back unconditionally, including down the no-op
-- mpvtk-active path the thumb section needed above: a section the HUD
-- turned off stays off for the session otherwise, which here is a library
-- that cannot be scrolled from the first video played.
fake.send("mpvtk-active", "yes")
eq(fake.log.enabled["mpvtk_wheel"], true,
   "browse came back from a summoned HUD with the wheel still declined")
fake.send("mpvtk-hud", "no")
scene({})
fake.advance(0.1)
fake.fire_timers()
eq(fake.log.enabled["mpvtk_wheel"], true,
   "a render after browse resumed took the wheel away again")

-- ============================================== scrollbar gutter is painted

-- layout.py reserves the gutter whenever a view HAS a bar, not only when its
-- content currently overflows -- it has no choice, because a full-bleed
-- header sizes itself during build, before anything has been measured, and
-- can only assume. So the reserved strip has to be painted here whether or
-- not there is anything to scroll, or an edge-to-edge backdrop stops 10px
-- short of an edge with nothing drawn at it [iw: "just a grey void on the
-- right side"].

local SUNKEN = "2a2a2a"                 -- state.tok.control_sunken
local THUMB = "666666"                  -- state.tok.scrollbar_thumb

local function filled(colour)
    local n = 0
    for _, sh in ipairs(fake.shapes()) do
        if sh.fill == colour then n = n + 1 end
    end
    return n
end

--- Push a scene and return with only ITS rectangles recorded. The reset
--- goes before the scene, not after the frame: the renderer paints when
--- something changed, so resetting afterwards and waiting for another frame
--- records nothing at all.
local function paint(nodes)
    fake.reset_draw()
    scene(nodes)
    fake.advance(0.1)
    fake.fire_timers()
end

paint({ vscroll("fits", 600, 400, { bar = true }) })
ok(filled(SUNKEN) == 1,
   "nothing was drawn in the gutter of a view with nothing to scroll",
   string.format("%d sunken rects", filled(SUNKEN)))
ok(filled(THUMB) == 0,
   "a thumb was drawn in a scrollbar that cannot be moved")

fake.reset_events()
fake.send("mpvtk-debug", fake.token({ cmd = "state" }))
ok(((last_event("debug_state") or {}).bars or {})["fits"] == nil,
   "an unscrollable bar left a drag target behind")

-- ...and the scrollable case still draws both, so the assertions above are
-- about the empty channel rather than about the scrollbar having gone away.
paint({ vscroll("over", 600, 6000, { bar = true }) })
ok(filled(SUNKEN) == 1 and filled(THUMB) == 1,
   "a scrollable view lost its track or its thumb",
   string.format("%d track, %d thumb", filled(SUNKEN), filled(THUMB)))

-- A view with no bar at all reserves nothing and must paint nothing.
paint({ vscroll("bare", 600, 6000) })
ok(filled(SUNKEN) == 0 and filled(THUMB) == 0,
   "a view with no scrollbar drew one anyway")

-- ============================================== scrollbar drag anchoring

-- The thumb is grabbed at a point, and that point stays under the pointer.
-- It used to be a delta from a parked offset multiplied by a LIVE
-- scroll_max, so a scroller that grew mid-drag mapped the same pointer
-- movement onto a bigger jump while the thumb got shorter -- and slid out
-- from under the cursor. That is #617 as the reporter met it: pages landing
-- while they dragged.

local function bars(id)
    fake.reset_events()
    fake.send("mpvtk-debug", fake.token({ cmd = "state" }))
    return ((last_event("debug_state") or {}).bars or {})[id]
end

local function repaint()
    fake.advance(0.1)
    fake.fire_timers()
end

scene({ vscroll("lib", 600, 6000, { bar = true }) })
repaint()
local bar = bars("lib")
ok(bar ~= nil, "the scroll container drew no scrollbar")

local GRAB = 5                          -- where on the thumb it is held
local py = bar.thumb_y + GRAB
fake.mouse(bar.x + 3, py)
fake.key("mbtn_left")                   -- press: the drag starts
py = py + 120
fake.mouse(bar.x + 3, py)
repaint()
ok(math.abs(bars("lib").thumb_y - (py - GRAB)) <= 1,
   "the thumb did not follow the pointer",
   string.format("thumb at %s, pointer holding %s",
                 tostring(bars("lib").thumb_y), tostring(py - GRAB)))

-- A page lands mid-drag: the content doubles under the thumb. The frame
-- that draws it is what re-measures the thumb, so the next pointer movement
-- is the one that has to land right -- and it does, because the grab is a
-- point on the thumb rather than a distance from an offset.
scene({ vscroll("lib", 600, 12000, { bar = true }) })
repaint()
py = py + 40
fake.mouse(bar.x + 3, py)
repaint()
ok(math.abs(bars("lib").thumb_y - (py - GRAB)) <= 1,
   "the thumb slid out from under the pointer when the content grew",
   string.format("thumb at %s, pointer holding %s",
                 tostring(bars("lib").thumb_y), tostring(py - GRAB)))

-- Release, so the drag does not eat the pointer for the tests below.
fake.send("mpvtk-debug", fake.token({ cmd = "click", x = 5, y = 5 }))

-- =================================================== HUD auto-hide

-- The controls' auto-hide is a policy (hud_autohide), and the pointer
-- resting ON them holds it off in every mode but 'always'. Reaching for a
-- button must not be a race against the timer.

-- Summoning the HUD is the one place the provisional guess is VISIBLE: the
-- flick that takes the pointer off the window is an in-window position with
-- hover=false, and believing it there raises the controls as you move away
-- from them. So the summon waits for a second such event -- the pointer
-- demonstrably still moving inside -- while everything else stays live on
-- the first, which is the whole point of being provisional.
fake.send("mpvtk-hud", "no")
fake.send("mpvtk-hud", "yes", fake.token({ hide = 4, mode = "hover" }))
fake.observe("mouse-pos", { x = 600, y = 300, hover = true })   -- records only
fake.reset_events()
fake.observe("mouse-pos", { x = 600, y = 360, hover = false })  -- the flick out
fake.send("mpvtk-debug", fake.token({ cmd = "state" }))
ok((last_event("debug_state") or {}).phud_shown ~= true,
   "moving the pointer OFF the window summoned the playback HUD")
fake.observe("mouse-pos", { x = 600, y = 420, hover = false })  -- still moving
fake.reset_events()
fake.send("mpvtk-debug", fake.token({ cmd = "state" }))
ok((last_event("debug_state") or {}).phud_shown == true,
   "a pointer still moving inside never summoned the HUD")
fake.send("mpvtk-hud", "no")
fake.send("mpvtk-active", "yes")

-- #767, and the failure it cost: the threshold is 2px of distance TRAVELLED
-- from where the pointer was when the HUD went idle, not 2px between two
-- consecutive notifications. Windows 11 reports motion a pixel at a time, and
-- against the per-event version this crawl covers 300px without ever
-- summoning -- which is a mouse that cannot raise the controls at all.
fake.send("mpvtk-hud", "no")
fake.send("mpvtk-hud", "yes", fake.token({ hide = 4, mode = "hover" }))
fake.observe("mouse-pos", { x = 300, y = 300, hover = true })   -- anchors
for step = 1, 300 do
    fake.observe("mouse-pos", { x = 300 + step, y = 300, hover = true })
end
fake.reset_events()
fake.send("mpvtk-debug", fake.token({ cmd = "state" }))
ok((last_event("debug_state") or {}).phud_shown == true,
   "a 300px crawl in 1px steps never summoned the playback HUD")

-- The contrast, so this cannot pass for a renderer that summons on anything:
-- the same handler, one event, and a pointer that has not moved at all.
fake.send("mpvtk-hud", "no")
fake.send("mpvtk-hud", "yes", fake.token({ hide = 4, mode = "hover" }))
fake.observe("mouse-pos", { x = 300, y = 300, hover = true })   -- anchors
fake.reset_events()
fake.observe("mouse-pos", { x = 300, y = 300, hover = true })   -- no movement
fake.send("mpvtk-debug", fake.token({ cmd = "state" }))
ok((last_event("debug_state") or {}).phud_shown ~= true,
   "a pointer that never moved summoned the playback HUD")
fake.observe("mouse-pos", { x = 400, y = 300, hover = true })   -- one 100px jump
fake.reset_events()
fake.send("mpvtk-debug", fake.token({ cmd = "state" }))
ok((last_event("debug_state") or {}).phud_shown == true,
   "a single 100px move did not summon the playback HUD")

-- #867: hud_wake_deadzone. Speaker vibration drifts the pointer a few
-- pixels; a wider deadzone must swallow that, still measured as distance
-- travelled (so #767's 1px crawl above keeps working at any width).
fake.send("mpvtk-hud", "no")
fake.send("mpvtk-hud", "yes", fake.token({ hide = 4, mode = "hover", deadzone = 20 }))
fake.observe("mouse-pos", { x = 300, y = 300, hover = true })   -- anchors
for step = 1, 15 do
    fake.observe("mouse-pos", { x = 300 + step, y = 300, hover = true })
end
fake.reset_events()
fake.send("mpvtk-debug", fake.token({ cmd = "state" }))
ok((last_event("debug_state") or {}).phud_shown ~= true,
   "15px of drift summoned the HUD through a 20px deadzone")
fake.observe("mouse-pos", { x = 325, y = 300, hover = true })
fake.reset_events()
fake.send("mpvtk-debug", fake.token({ cmd = "state" }))
ok((last_event("debug_state") or {}).phud_shown == true,
   "25px of travel did not summon the HUD through a 20px deadzone")
fake.send("mpvtk-hud", "no")
fake.send("mpvtk-active", "yes")

local function hud_engage(opts)
    fake.send("mpvtk-hud", "no")
    fake.send("mpvtk-hud", "yes", fake.token(opts or {}))
    -- Pointer movement is what summons an idle HUD, and the first event
    -- after engaging only records the position.
    fake.observe("mouse-pos", { x = 600, y = 300, hover = true })
    fake.observe("mouse-pos", { x = 600, y = 360, hover = true })
    -- What hud.py pushes once summoned: two bars carrying the ids
    -- phud_busy tests the pointer against.
    scene({ { id = "hud-topbar", t = "rect", x = 0, y = 0, w = 1280, h = 60 },
            { id = "hud-bar", t = "rect", x = 0, y = 640, w = 1280, h = 80 } })
end

local function hud_pointer(x, y)
    fake.observe("mouse-pos", { x = x, y = y, hover = true })
end

local function hud_wait()
    fake.advance(30)
    fake.fire_timers()
end

local function hud_hidden()
    local ev = last_event("hud")
    return ev ~= nil and ev.active == false
end

hud_engage({ hide = 4, mode = "hover" })
hud_pointer(600, 680)          -- onto the bar
fake.reset_events()
hud_wait()
ok(not hud_hidden(), "the controls stay up while the pointer is on them")

hud_pointer(600, 300)          -- back over the picture
fake.reset_events()
hud_wait()
ok(hud_hidden(), "they hide once the pointer is off them")

-- 'always' does not care where the pointer is.
hud_engage({ hide = 4, mode = "always" })
hud_pointer(600, 680)
fake.reset_events()
hud_wait()
ok(hud_hidden(), "'always' hides them even under the pointer")

-- A zero delay is only meaningful as "gone when not hovered", so it forces
-- that mode however the mode was set.
hud_engage({ hide = 0, mode = "always" })
hud_pointer(600, 680)
fake.reset_events()
hud_wait()
ok(not hud_hidden(),
   "a zero delay still holds while the pointer is on the controls")

-- Paused playback stopped being a rule and became a mode.
fake.log.props["pause"] = true
hud_engage({ hide = 4, mode = "paused" })
hud_pointer(600, 300)
fake.reset_events()
hud_wait()
ok(not hud_hidden(), "'paused' keeps them up on a paused film")

hud_engage({ hide = 4, mode = "hover" })
hud_pointer(600, 300)
fake.reset_events()
hud_wait()
ok(hud_hidden(), "the default hides them on a paused film")
fake.log.props["pause"] = nil

-- "The pointer is on the controls" has to mean the pointer was PUT there.
-- A mouse that has sat untouched wherever it was left is not reaching for
-- anything, and treating it as a hover left a keyboard-summoned HUD up for
-- ever. (It is also how a bare X server reads: the pointer parks at 0,0 and
-- the top bar is drawn under it.)
--- The two bars, as hud.py pushes them once the HUD is up. A hide clears
--- the renderer's node table (ui_suspend), so this has to be re-sent after
--- every summon -- which is exactly what the browser does.
local function hud_bars()
    scene({ { id = "hud-topbar", t = "rect", x = 0, y = 0, w = 1280, h = 60 },
            { id = "hud-bar", t = "rect", x = 0, y = 640, w = 1280, h = 80 } })
end

-- A caller that sends no opts at all gets the toolkit's own default, not
-- the 0.5s floor: `or 0` folded "absent" into "zero", and zero is
-- meaningful here (it forces hover mode), so PHUD_HIDE.def was unreachable.
fake.send("mpvtk-hud", "no")
fake.send("mpvtk-hud", "yes")
hud_pointer(600, 300)
hud_pointer(600, 310)
hud_bars()
fake.reset_events()
fake.advance(1.0)
fake.fire_timers()
ok(not hud_hidden(), "no opts hid the controls after under a second")
hud_wait()
ok(hud_hidden(), "...and then never hid them at all")

fake.send("mpvtk-hud", "no")
fake.send("mpvtk-hud", "yes", fake.token({ hide = 4, mode = "hover" }))
-- The first pointer event after engaging only records the position, so this
-- parks the mouse on the bar without summoning anything.
hud_pointer(600, 680)
fake.send("mpvtk-hud-summon", "nav")
hud_bars()
fake.reset_events()
hud_wait()
ok(hud_hidden(), "a key summon under an unmoved pointer still auto-hides")

-- ...and moving it there does hold them, which is the case that gate must
-- not have broken. (Two events again: the first after a hide only records
-- the position, the second is movement and summons.)
hud_pointer(600, 680)
hud_pointer(600, 690)
hud_bars()
fake.reset_events()
hud_wait()
ok(not hud_hidden(), "moving the pointer onto them holds them up again")

-- A pointer that leaves the window entirely takes its position with it.
-- mpv keeps reporting the last coordinates with hover=false, which used to
-- read as a mouse still resting on the bar.
fake.observe("mouse-pos", { x = 600, y = 690, hover = false })
fake.reset_events()
hud_wait()
ok(hud_hidden(), "a pointer that left the window stops holding them up")

-- ================================================== scrub preview bubble

-- The seek bar's trickplay/chapter/timestamp bubble is drawn HERE. It used
-- to be a scene node Python rebuilt from a throttled hover event, which is
-- why it trailed the pointer (#618) and why its width was a guess that only
-- came out right when a thumbnail was the widest thing in it (#612).

local function pv_paint()
    fake.advance(0.1)
    fake.fire_timers()
end

--- The bubble's rect, or nil when it is not up.
local function preview()
    fake.reset_events()
    fake.send("mpvtk-debug", fake.token({ cmd = "state" }))
    return (last_event("debug_state") or {}).preview
end

--- The summoned HUD's seek bar as hud.py lays it out: 10 minutes over a
--- 1080px node at x=100, so the track runs 108..1172 and its midpoint is
--- 5:00.
local function seek_scene()
    scene({ { id = "hud-bar", t = "rect", x = 0, y = 640, w = 1280, h = 80 },
            { id = "hud-seek", t = "slider", x = 100, y = 660, w = 1080,
              h = 26, min = 0, max = 600, value = 0, pv = true } })
end

hud_engage({ hide = 4, mode = "hover" })
seek_scene()
hud_pointer(640, 300)
pv_paint()
ok(preview() == nil, "no bubble with the pointer off the bar")

hud_pointer(640, 670)
pv_paint()
local pv = preview()
ok(pv ~= nil, "the bubble appears with the pointer on the bar")
ok(pv and math.abs(pv.secs - 300) < 1,
   "the bubble reads the position under the pointer",
   pv and ("secs=" .. tostring(pv.secs)))
ok(pv and pv.y + pv.h <= 660, "the bubble sits above the bar it describes")

-- #612: the box is centred on the position it describes, whatever is in it.
-- Python assumed a flat 136px and drew whatever the content came to, so a
-- short chapter title pulled the bubble left of the point it was labelling.
ok(pv and math.abs((pv.x + pv.w / 2) - 640) < 2,
   "the bubble is centred on the pointer",
   pv and ("centre=" .. tostring(pv.x + pv.w / 2)))

-- No trickplay data yet, so no frame: the bubble is text only.
eq(pv and pv.frame, nil, "no frame before any trickplay data arrives")

-- ...and no overlay was issued for it either.
local function preview_overlay()
    local found
    for _, c in ipairs(fake.log.commands) do
        if c[1] == "overlay-add" and c[5] == "/tiles.bin" then found = c end
    end
    return found
end

fake.log.commands = {}
hud_pointer(640, 671)
pv_paint()
ok(preview_overlay() == nil, "a bubble with no tiles issues no overlay")

-- BIF tiles: 10s apart, so 5:00 is frame 30 and its bytes start at
-- 30 * w * h * 4 -- the offset argument, which is what lets the renderer
-- read one frame out of a file of them without decoding anything.
fake.send("shim-trickplay-bif", "60", "10000", "32", "18", "/tiles.bin")
fake.log.commands = {}
hud_pointer(640, 672)
pv_paint()
local ov = preview_overlay()
ok(ov ~= nil, "the trickplay frame is composited into the bubble")
eq(ov and tonumber(ov[6]), 30 * 32 * 18 * 4,
   "the overlay reads the frame for the hovered position")
eq(preview().frame, 30, "the bubble reports the frame it drew")

-- Past the end of the tiles clamps rather than reading past EOF, which
-- mpv mmaps and would answer with SIGBUS.
fake.send("shim-trickplay-bif", "10", "10000", "32", "18", "/tiles.bin")
hud_pointer(1100, 672)
pv_paint()
eq(preview().frame, 9, "a position past the last tile clamps to it")

-- ...and so does a position the loaded WINDOW does not reach, which is the
-- same hazard from the other direction. The file holds frames
-- [first, first + count) of a video `total` frames long, so a position has
-- to be turned into a frame against the video and then rebased onto the
-- file. Indexing a 20-frame mapping with frame 50 is exactly the read past
-- EOF that mpv answers with SIGBUS.
local function trickplay_request()
    for _, c in ipairs(fake.log.commands) do
        if c[1] == "script-message" and c[2] == "shim-trickplay-need" then
            return tonumber(c[3])
        end
    end
end

local function trickplay_asks()
    local n = 0
    for _, c in ipairs(fake.log.commands) do
        if c[1] == "script-message" and c[2] == "shim-trickplay-need" then
            n = n + 1
        end
    end
    return n
end

-- 10s cadence, 100 frames of video (the seek bar's whole 10 minutes), file
-- holds frames 40..59 -- 6:40 to 9:50.
fake.send("shim-trickplay-bif", "20", "10000", "32", "18", "/tiles.bin",
          "40", "100")
fake.log.commands = {}
hud_pointer(640, 672)                   -- 5:00 -> frame 30, before the window
pv_paint()
ok(preview() ~= nil, "the bubble went away outside the window")
ok(preview_overlay() == nil,
   "a frame outside the window was composited anyway -- that offset is "
   .. "past the end of the mapping")
eq(trickplay_request(), 300, "no window was asked for at the gap")

-- The ask is once per FRAME INDEX, not once per drawn frame: it sits in the
-- draw path and runs for as long as the pointer stays outside the window.
--
-- The pointer has to actually move, and the repaints have to actually
-- happen. One frame is 10s, which is ~17.7px of this bar, so 645 and 650
-- are both still frame 30 -- two renders, same index, and the guard is the
-- only thing that can suppress the second ask. Two bare pv_paint()s in a
-- row render ZERO times (a one-shot timer self-disables and nothing
-- invalidated), so a test built on those passes with the guard deleted.
fake.log.commands = {}
hud_pointer(645, 672)
pv_paint()
hud_pointer(650, 672)
pv_paint()
eq(trickplay_asks(), 0, "the request repeats for every render of one frame")

-- ...but a different frame index is a different question, and must ask.
-- Without this the test above would also pass if nothing ever asked at all.
fake.log.commands = {}
hud_pointer(700, 672)                   -- ~5:33 -> frame 33, still outside
pv_paint()
eq(trickplay_asks(), 1, "moving to another missing frame asked nothing")

-- 7:30 is frame 45, which the file holds as its frame 5.
fake.log.commands = {}
hud_pointer(906, 672)
pv_paint()
local win_ov = preview_overlay()
ok(win_ov ~= nil, "a frame inside the window was not drawn")
eq(win_ov and tonumber(win_ov[6]), (45 - 40) * 32 * 18 * 4,
   "the overlay offset was not rebased onto the window")
eq(trickplay_request(), nil, "asked for a window it already had")

-- The frames are decoded at the server's preview width, a PHYSICAL size, so
-- at 2x the frame is half the size of the bubble drawn around it. The last
-- argument is `thumbnail_scale` ("auto" follows the UI scale), and mpv 0.38+
-- scales an overlay on the GPU when handed a display size (dw/dh) -- so the
-- file, and mpv's copy of the frame, stay the size they were.
-- `test_renderer_lua.py` runs this file again as an mpv without dw/dh.
local OLD_OVERLAY = os.getenv("JMS_TEST_NO_OVERLAY_SCALE") ~= nil
fake.send("shim-trickplay-bif", "20", "10000", "32", "18", "/tiles.bin",
          "40", "100", "2")
fake.log.commands = {}
hud_pointer(907, 672)                   -- still 7:30, frame 45
pv_paint()
local sc = preview_overlay()
ok(sc ~= nil, "a scaled frame was not drawn")
eq(sc and tonumber(sc[6]), (45 - 40) * 32 * 18 * 4,
   "scaling moved the frame's offset")
eq(sc and tonumber(sc[8]), 32, "the frame was not read at its own width")
eq(sc and tonumber(sc[9]), 18, "the frame was not read at its own height")
if OLD_OVERLAY then
    eq(sc and #sc, 10, "passed a display size to an mpv that rejects one")
    ok(preview().w < 64 + 16, "the bubble grew for a frame drawn at 1x")
else
    eq(sc and tonumber(sc[11]), 64, "the frame was not drawn at 2x")
    eq(sc and tonumber(sc[12]), 36, "the frame height was not drawn at 2x")
    ok(preview().w >= 64 + 16, "the bubble did not grow around the 2x frame")
end

-- Partly covered. A floating layer occludes images, so the frame is cut into
-- pieces in DISPLAY pixels, and each piece's source rectangle is that piece
-- divided back down. This is the one place a scaled frame can read outside
-- itself -- past the end of the file on mpv's file path, and a SIGSEGV on
-- the `&address` memory path (jellyfin_mpv_shim/mpvtk/GUIDE.md section 5) --
-- so check every
-- piece against the frame's own 32x18, not only that something was drawn.
scene({ { id = "hud-bar", t = "rect", x = 0, y = 640, w = 1280, h = 80 },
        { id = "hud-seek", t = "slider", x = 100, y = 660, w = 1080,
          h = 26, min = 0, max = 600, value = 0, pv = true },
        -- Down to the bar and no further: the pointer on the bar has to
        -- stay on the bar, and the frame above it has to be covered across
        -- its whole height, or a strip below the layer is (correctly)
        -- drawn full width.
        { id = "toast", t = "layer", kind = "float",
          x = 0, y = 0, w = 907, h = 638 } })
fake.log.commands = {}
hud_pointer(907, 671)
pv_paint()
local frame_base = (45 - 40) * 32 * 18 * 4
local pieces = 0
for _, c in ipairs(fake.log.commands) do
    if c[1] == "overlay-add" and c[5] == "/tiles.bin" then
        pieces = pieces + 1
        local rel = tonumber(c[6]) - frame_base
        local w, h, stride = tonumber(c[8]), tonumber(c[9]), tonumber(c[10])
        local sy, sx = math.floor(rel / stride), (rel % stride) / 4
        ok(rel >= 0 and sx + w <= 32 and sy + h <= 18,
           "a piece of the scaled frame reads outside the frame",
           string.format("src %d,%d %dx%d", sx, sy, w, h))
        ok(tonumber(c[3]) >= 907 + 2,
           "a piece of the frame was drawn under the layer covering it",
           "x=" .. tostring(c[3]))
        if not OLD_OVERLAY then
            ok(c[11] and math.abs(tonumber(c[11]) - 2 * w) <= 2,
               "a covered piece was not scaled with the rest of the frame",
               string.format("w=%s dw=%s", tostring(w), tostring(c[11])))
        end
    end
end
ok(pieces >= 1, "the uncovered part of the frame was not drawn at all")
seek_scene()

-- "auto" is the UI scale: the bubble's padding and type follow it already,
-- so a frame that did not would shrink inside its own box.
fake.send("shim-trickplay-bif", "20", "10000", "32", "18", "/tiles.bin",
          "40", "100", "auto")
fake.send("mpvtk-scale", fake.token({ s = 2 }))
fake.log.commands = {}
hud_pointer(908, 672)
pv_paint()
sc = preview_overlay()
ok(sc ~= nil, "no frame drawn at a 2x UI scale")
eq(sc and sc[11] and tonumber(sc[11]), (not OLD_OVERLAY) and 64 or nil,
   "auto did not follow the UI scale")
fake.send("mpvtk-scale", fake.token({ s = 1 }))
fake.send("shim-trickplay-bif", "20", "10000", "32", "18", "/tiles.bin",
          "40", "100")

-- The chapter-image fallback indexes by chapter start instead of a cadence.
fake.send("shim-trickplay-chapters", "32", "18", "/tiles.bin", "0,120,480")
hud_pointer(640, 673)
pv_paint()
eq(preview().frame, 1, "chapter tiles index by start time (5:00 is in #2)")

-- The bytes are unlinked right after the clear, so the renderer must stop
-- pointing at them before that happens.
fake.send("shim-trickplay-clear")
fake.log.commands = {}
hud_pointer(640, 674)
pv_paint()
ok(preview() ~= nil, "the bubble survives the tiles going away")
ok(preview_overlay() == nil, "...but stops reading the cleared file")

-- The pointer leaving the bar takes it away.
hud_pointer(640, 300)
pv_paint()
ok(preview() == nil, "the bubble goes with the pointer")

-- Releasing a drag must not make the bubble jump. A drag returns out of
-- on_mouse_move before the hover tracking, so the position it falls back to
-- when the button comes up has to have been kept current on the way.
hud_pointer(400, 672)                   -- park the pointer left of centre
pv_paint()
local before = preview().secs
fake.mouse(900, 672)
fake.key("mbtn_left")                   -- press ON the bar: the drag starts
fake.mouse(1000, 672)                   -- ...and drags right
pv_paint()
local dragged = preview().secs
ok(dragged > before, "the bubble did not follow the drag",
   string.format("%s -> %s", tostring(before), tostring(dragged)))
fake.send("mpvtk-debug", fake.token({ cmd = "click", x = 1000, y = 672 }))
-- The release itself requests no render, so pv_rect still holds the rect
-- painted DURING the drag -- which is the right answer either way and made
-- this test pass on unfixed code. Push the scene Python pushes in response
-- to the commit, which is what actually repaints, then look.
seek_scene()
pv_paint()
ok(preview() ~= nil and math.abs(preview().secs - dragged) < 2,
   "releasing the drag snapped the bubble back to where it started",
   string.format("released at %s, was dragged to %s",
                 tostring(preview() and preview().secs), tostring(dragged)))

-- A chapter name comes from container metadata and can run to a sentence.
-- clamp() returns its LOW bound when hi < lo, so an over-wide bubble pinned
-- itself at x=8 and ran off the right edge -- and stopped being centred on
-- the position it labels, which is #612 all over again.
fake.log.props["chapter-list"] = {
    { title = string.rep("A very long chapter name ", 12), time = 0 },
}
fake.observe("chapter-list", fake.log.props["chapter-list"])
hud_pointer(640, 675)
pv_paint()
local wide = preview()
ok(wide ~= nil, "no bubble to measure")
ok(wide and wide.x >= 0 and wide.x + wide.w <= 1280,
   "the bubble runs off the window",
   wide and string.format("x=%d w=%d right=%d", wide.x, wide.w,
                          wide.x + wide.w))
ok(wide and math.abs((wide.x + wide.w / 2) - 640) < 2,
   "a long chapter name knocked the bubble off centre",
   wide and ("centre=" .. tostring(wide.x + wide.w / 2)))
fake.observe("chapter-list", {})

-- A bar that does not ask for a preview never gets one: this is opt-in
-- (the volume slider is the same widget).
scene({ { id = "hud-bar", t = "rect", x = 0, y = 640, w = 1280, h = 80 },
        { id = "hud-vol", t = "slider", x = 100, y = 660, w = 1080,
          h = 26, min = 0, max = 100, value = 50 } })
hud_pointer(642, 670)
pv_paint()
ok(preview() == nil, "a slider without pv draws no bubble")

-- =========================================== keyboard scrolling (PGUP/etc)

-- The arrows are focus navigation and stay that way; these four are the
-- keys nothing was reaching. The target is the focused node's own scroller,
-- or the tallest one in the scene when nothing is focused.
local function keypress(name)
    local fn = fake.log.keybinds["mpvtk_nav_" .. name]
    ok(fn ~= nil, "no binding for " .. name)
    if fn then fn() end
end

fake.send("mpvtk-active", "no")
fake.send("mpvtk-active", "yes")     -- a clean browse state
scene({ vscroll("body", 400, 4000) })
eq(offset("body"), 0, "a fresh container should start at the top")

keypress("PGDWN")
eq(offset("body"), 400, "PGDWN did not page down by a viewport")
keypress("PGDWN")
eq(offset("body"), 800, "a second PGDWN did not page again")
keypress("PGUP")
eq(offset("body"), 400, "PGUP did not page back")

keypress("END")
eq(offset("body"), 3600, "END did not go to the bottom (ch - h)")
keypress("PGDWN")
eq(offset("body"), 3600, "PGDWN past the end should clamp, not overrun")
keypress("HOME")
eq(offset("body"), 0, "HOME did not go back to the top")

-- A scroller with nothing to scroll is not a target, and neither is a
-- horizontal one: PGUP/PGDWN are a vertical gesture.
scene({ vscroll("short", 400, 100),
        { id = "row", t = "scroll", axis = "x", x = 0, y = 0,
          w = 400, h = 100, cw = 4000, ch = 100 } })
keypress("PGDWN")
eq(offset("short"), 0, "paged a container with nothing to scroll")
eq(offset("row"), 0, "PGDWN scrolled a horizontal carousel")

-- An open popup floats over the page; scrolling what is behind it is never
-- what was meant. Same rule on_wheel applies to the wheel.
scene({ vscroll("body", 400, 4000),
        { id = "dd", t = "dropdown", x = 10, y = 10, w = 200, h = 30,
          items = { "a", "b", "c", "d", "e", "f", "g", "h" }, sel = 0 } })
keypress("PGDWN")
eq(offset("body"), 400, "sanity: the page pages with no popup open")
click("dd")                          -- open the dropdown
keypress("PGDWN")
eq(offset("body"), 400, "PGDWN scrolled the page behind an open popup")
scene({})                            -- drop the popup with the scene

-- ===================================== mpv's console owns the keyboard

-- Our ENTER/arrow bindings are FORCED, so they outrank the console's own
-- input: typing a command and pressing ENTER summoned the HUD and toggled
-- pause instead of running it.
-- force a real transition into browse: the tests above leave the renderer
-- in HUD mode, where the arrows are mpv's seek keys
fake.send("mpvtk-active", "no")
fake.send("mpvtk-active", "yes")
ok(fake.log.keybinds["mpvtk_nav_ENTER"] ~= nil,
   "browse should own ENTER before the console")

fake.observe("user-data/mpv/console/open", true)
ok(fake.log.keybinds["mpvtk_nav_ENTER"] == nil,
   "the console is up and ENTER is still ours")
ok(fake.log.keybinds["mpvtk_nav_UP"] == nil,
   "the console is up and the arrows are still ours")

fake.observe("user-data/mpv/console/open", false)
ok(fake.log.keybinds["mpvtk_nav_ENTER"] ~= nil,
   "ENTER was not taken back when the console closed")
ok(fake.log.keybinds["mpvtk_nav_UP"] ~= nil,
   "the arrows were not taken back when the console closed")

-- Restore puts back what was BOUND, not what some second copy of
-- ui_resume's rules thinks should be. During plain playback the arrows are
-- mpv's seek keys and nav is suspended, so closing the console there must
-- not hand them to us.
fake.send("mpvtk-active", "no")
ok(fake.log.keybinds["mpvtk_nav_ENTER"] == nil, "playback should not own ENTER")
fake.observe("user-data/mpv/console/open", true)
fake.observe("user-data/mpv/console/open", false)
ok(fake.log.keybinds["mpvtk_nav_ENTER"] == nil,
   "closing the console bound nav keys that were not bound before it opened")
fake.send("mpvtk-active", "yes")

-- ...but "what was bound" is a snapshot, and the LIFECYCLE moves underneath
-- it: the pointer can summon the HUD while the console is up. Restoring the
-- idle HUD's summon surface over a HUD that is now SHOWN takes mbtn_left back
-- for click-to-pause, so the bar's own buttons stop responding -- a mouse
-- that has gone dead with the controls in plain sight, and nothing on screen
-- to say why.
fake.send("mpvtk-hud", "no")
fake.send("mpvtk-hud", "yes", fake.token({ hide = 4, mode = "hover" }))
ok(fake.log.keybinds["mpvtk_phud_click"] ~= nil,
   "sanity: an idle HUD takes the click for click-to-pause")
fake.observe("user-data/mpv/console/open", true)
ok(fake.log.keybinds["mpvtk_phud_click"] == nil,
   "the console is up and the summon surface is still ours")
fake.observe("mouse-pos", { x = 600, y = 300, hover = true })
fake.observe("mouse-pos", { x = 600, y = 360, hover = true })
fake.reset_events()
fake.send("mpvtk-debug", fake.token({ cmd = "state" }))
ok((last_event("debug_state") or {}).phud_shown == true,
   "sanity: pointer movement summons the HUD even with the console up")
fake.observe("user-data/mpv/console/open", false)
ok(fake.log.keybinds["mpvtk_phud_click"] == nil,
   "closing the console gave the shown HUD's clicks back to click-to-pause")

-- The same restore also replaces the wake key's upgrade-to-keyboard binding
-- with a cold summon, which is already a no-op on a HUD that is up: the bar
-- can then never be driven from the keyboard at all.
fake.key("mpvtk_wake")
fake.reset_events()
fake.send("mpvtk-debug", fake.token({ cmd = "state" }))
ok((last_event("debug_state") or {}).phud_kbd == true,
   "the wake key no longer upgrades a mouse-summoned HUD to keyboard driving")

fake.send("mpvtk-hud", "no")
fake.send("mpvtk-active", "yes")

-- **The state nothing described.** A HUD summoned by the POINTER keeps the
-- wake key bound to the upgrade-to-keyboard handler, while kb_summon was
-- cleared on the way in -- so all three tracked flags read false with ENTER
-- still ours, and the console was typed into a key that raised the HUD.
fake.send("mpvtk-hud", "no")
fake.send("mpvtk-hud", "yes", fake.token({ hide = 4, mode = "hover" }))
fake.observe("mouse-pos", { x = 600, y = 300, hover = true })
fake.observe("mouse-pos", { x = 600, y = 360, hover = true })
fake.reset_events()
fake.send("mpvtk-debug", fake.token({ cmd = "state" }))
ok((last_event("debug_state") or {}).phud_shown == true,
   "fixture: the pointer never summoned the HUD")
ok(fake.log.keybinds["mpvtk_wake"] ~= nil,
   "fixture: a mouse-summoned HUD should keep the wake key")
fake.observe("user-data/mpv/console/open", true)
ok(fake.log.keybinds["mpvtk_wake"] == nil,
   "the console is up and ENTER still raises the HUD")
fake.observe("user-data/mpv/console/open", false)
ok(fake.log.keybinds["mpvtk_wake"] ~= nil,
   "closing the console left the HUD with no way to take the keyboard")
fake.send("mpvtk-hud", "no")
fake.send("mpvtk-active", "yes")

-- **A lifecycle transition during the loan records an intent; it does not
-- take the keys back.** Playback starting while the console is open used to
-- re-bind the idle HUD's summon surface straight over it, so ENTER raised the
-- controls instead of running the command being typed.
fake.observe("user-data/mpv/console/open", true)
fake.send("mpvtk-hud", "no")
fake.send("mpvtk-hud", "yes", fake.token({ hide = 4, mode = "hover" }))
ok(fake.log.keybinds["mpvtk_wake"] == nil,
   "a HUD engaged during the loan took the console's ENTER")
ok(fake.log.keybinds["mpvtk_phud_click"] == nil,
   "a HUD engaged during the loan took the console's mouse button")
fake.observe("user-data/mpv/console/open", false)
ok(fake.log.keybinds["mpvtk_wake"] ~= nil,
   "the summon surface was never handed back after the console closed")
fake.send("mpvtk-hud", "no")
fake.send("mpvtk-active", "yes")

-- **The HUD must still let go while the console is up**, which is what makes
-- the ESC and F12 it holds a papercut rather than a trap: mpv's console keeps
-- `ctrl+[` (and a click) to close on, and both of ours come back the moment
-- the bar hides. The auto-hide is a renderer timer and the loan does not touch
-- it, so a pointer that stops moving -- and is not resting on the controls --
-- takes the bar down and hands ESC back.
fake.send("mpvtk-hud", "no")
fake.send("mpvtk-hud", "yes", fake.token({ hide = 4, mode = "hover" }))
fake.observe("user-data/mpv/console/open", true)
fake.observe("mouse-pos", { x = 600, y = 300, hover = true })
fake.observe("mouse-pos", { x = 600, y = 360, hover = true })   -- summons
-- the bars hud.py draws, with the pointer in the gap between them
scene({ { id = "hud-topbar", t = "rect", x = 0, y = 0, w = 1280, h = 60 },
        { id = "hud-bar", t = "rect", x = 0, y = 640, w = 1280, h = 80 } })
ok(fake.log.keybinds["mpvtk_phud_esc"] ~= nil,
   "fixture: a shown HUD should hold ESC")
ok(fake.log.keybinds["mpvtk_hud"] ~= nil,
   "fixture: a shown HUD should hold F12")
fake.advance(5)
fake.fire_timers()
fake.reset_events()
fake.send("mpvtk-debug", fake.token({ cmd = "state" }))
ok((last_event("debug_state") or {}).phud_shown ~= true,
   "the HUD never auto-hid while the console was up")
ok(fake.log.keybinds["mpvtk_phud_esc"] == nil,
   "the HUD hid but kept ESC, so the console cannot close on it")
ok(fake.log.keybinds["mpvtk_hud"] == nil,
   "the HUD hid but kept F12")
ok(fake.log.keybinds["mpvtk_wake"] == nil,
   "hiding under the console took ENTER back for the summon surface")
fake.observe("user-data/mpv/console/open", false)
fake.send("mpvtk-hud", "no")
fake.send("mpvtk-active", "yes")

-- The NAV half of the same rule, which the cases above cannot reach: the
-- console can be open across a transition in either direction.
--
-- Browse -> suspended, decided while the console holds the keys. Restoring
-- "nav was bound" here hands the arrows, ENTER and TAB to an invisible
-- renderer for the whole of playback -- and `phud.mode` does not stand in for
-- "the UI owns the keyboard", because it is only ever true under osc_style
-- mpvtk; with a lua OSC a suspended player has no HUD mode at all.
fake.observe("user-data/mpv/console/open", true)
fake.send("mpvtk-active", "no")
fake.observe("user-data/mpv/console/open", false)
ok(fake.log.keybinds["mpvtk_nav_ENTER"] == nil,
   "closing the console bound nav keys over suspended playback")
fake.send("mpvtk-active", "yes")

-- ...and the other way: suspended -> browse, which the `mpvtk-active`
-- handler records into the snapshot rather than binding behind the console.
fake.send("mpvtk-active", "no")
fake.observe("user-data/mpv/console/open", true)
fake.send("mpvtk-active", "yes")
fake.observe("user-data/mpv/console/open", false)
ok(fake.log.keybinds["mpvtk_nav_ENTER"] ~= nil,
   "browse came back from the console with no arrow, ENTER or TAB")

-- A keyboard-driven HUD owns them too, and it is not browse: `state.active`
-- alone would refuse them.
fake.send("mpvtk-hud", "no")
fake.send("mpvtk-hud", "yes", fake.token({ grab = true, hide = 4,
                                           mode = "hover" }))
fake.observe("mouse-pos", { x = 600, y = 300, hover = true })
fake.observe("mouse-pos", { x = 600, y = 360, hover = true })
fake.observe("user-data/mpv/console/open", true)
fake.observe("user-data/mpv/console/open", false)
ok(fake.log.keybinds["mpvtk_nav_ENTER"] ~= nil,
   "a keyboard-driven HUD lost its arrows to the console")
fake.send("mpvtk-hud", "no")
fake.send("mpvtk-active", "yes")

-- ==================================================== what gets drawn
--
-- Two things in this file live entirely in the drawing and are invisible to
-- every other assertion here: which colour says "this is the one you have
-- chosen", and whether a constant baked into a draw call follows the UI
-- scale. Both were reported as bugs in #620.

--- Push `nodes`, run `setup` against them, and return the rectangles the
--- next repaint drew. `setup` runs after the scene so it can click things
--- that only exist once the scene is up.
local function painted(nodes, setup)
    scene(nodes)
    if setup then setup() end
    fake.reset_draw()
    fake.advance(1.0)
    fake.fire_timers()
    return fake.shapes()
end

--- Rows drawn in `colour`, as a list of {opaque=bool} in draw order.
local function fills(shapes, colour)
    local out = {}
    for _, s in ipairs(shapes) do
        if s.fill == colour then
            out[#out + 1] = { opaque = (s.alpha or 255) >= 255, y = s.y }
        end
    end
    return out
end

local function count_solid(shapes, colour)
    local n = 0
    for _, s in ipairs(fills(shapes, colour)) do
        if s.opaque then n = n + 1 end
    end
    return n
end

local function any_fill(shapes, colour)
    return #fills(shapes, colour) > 0
end

-- The tokens are the stock ones (nothing has pushed mpvtk-theme), so the
-- accent is 7aa2f7 and control_bg -- the old selection fill -- is 333333.
local ACCENT, CONTROL_BG = "7aa2f7", "333333"

local DD = { id = "dd", t = "dropdown", x = 40, y = 40, w = 200, h = 30,
             size = 18, items = { "Auto", "1080p", "720p" }, sel = 1 }

local dd_shapes = painted({ DD }, function() click("dd") end)
ok(count_solid(dd_shapes, ACCENT) == 1,
   "the selected popup row is drawn in the accent",
   "selection used to take control_bg, one step off popup_bg -- #620")
ok(not any_fill(dd_shapes, CONTROL_BG),
   "the popup no longer draws the near-invisible old selection fill")

click("dd")     -- close it again, so later scenes are unaffected

-- The weak state is the ACCENT AT LOW ALPHA, not a grey token. control_hover
-- over popup_bg is BUTTON_ACTIVE over PANEL_BG, which in four of the six
-- shipped themes is a weaker contrast than the fill #620 was filed about --
-- and in jf-wmc is 1.00:1, the same relative luminance, ie. not drawn.
-- Derived from the accent it cannot collapse into the background unless the
-- accent already has.
local dd_hover = painted({ DD }, function()
    click("dd")
    fake.mouse(140, 78)      -- into the popup, on a row that is NOT selected
end)
local washes = fills(dd_hover, ACCENT)
ok(#washes >= 2, "a hovered popup row is highlighted at all",
   string.format("%d accent rows drawn", #washes))
ok(count_solid(dd_hover, ACCENT) == 1,
   "exactly one popup row is solid -- the selected one",
   "the hover must not be mistakable for the selection")
click("dd")

-- A context menu is not a ranked list: it is a list of actions, the gear
-- menu marks its current option with a check icon rather than a highlighted
-- row, and with no keyboard cursor up the pointer is the only cursor there
-- is. So hover keeps the solid accent it has always had -- demoting it along
-- with the dropdown's would have taken the feedback off every menu in the
-- app to fix a problem menus do not have.
local MENU = { id = "mnu", t = "menu", x = 40, y = 40, w = 200, rh = 30,
               size = 18, items = { "Screenshot", "Playback Data" } }
-- Parked by coordinate rather than by id: a menu carries `rh`, not `h`, so
-- the debug hover command has no box to find the centre of.
local menu_shapes = painted({ MENU }, function() fake.mouse(140, 55) end)
ok(count_solid(menu_shapes, ACCENT) == 1,
   "a hovered menu row keeps the solid accent")

-- ...but once a keyboard cursor is up, the two are the same kind of thing
-- and only ONE may be strong. Both took the accent, so a right-click
-- followed by Down painted two rows identically -- and ENTER and a click
-- would then act on different ones.
local menu_nav = painted({ MENU }, function()
    fake.mouse(140, 55)                                  -- pointer on row 0
    fake.send("mpvtk-debug", fake.token({ cmd = "nav", dir = "down" }))
end)
ok(count_solid(menu_nav, ACCENT) == 1,
   "the keyboard cursor and the pointer drew two identical rows",
   string.format("%d solid accent rows", count_solid(menu_nav, ACCENT)))
ok(#fills(menu_nav, ACCENT) >= 2,
   "the pointer stopped being drawn at all once the cursor moved")

-- Scale. A seek bar's track, chapter slits and thumb are constants of the
-- draw rather than fields of the node, so scale_scene never reaches them --
-- they were left at 1x inside a HUD that had otherwise doubled.
local SEEK = { id = "seek", t = "slider", x = 0, y = 100, w = 400, h = 26,
               min = 0, max = 100, value = 50, ov = true,
               marks = { 0.25, 0.75 } }

--- The chapter slit: the narrowest rectangle the slider drew.
local function slit_w(shapes)
    local narrowest
    for _, s in ipairs(shapes) do
        if s.h > 0 and s.w > 0 and (not narrowest or s.w < narrowest) then
            narrowest = s.w
        end
    end
    return narrowest
end

fake.send("mpvtk-scale", fake.token({ s = 1 }))
local at1x = slit_w(painted({ SEEK }))
fake.send("mpvtk-scale", fake.token({ s = 2 }))
local at2x = slit_w(painted({ SEEK }))
ok(at1x and at2x and at2x > at1x * 1.5,
   "chapter marks follow the UI scale",
   string.format("1x drew %s wide, 2x drew %s", tostring(at1x),
                 tostring(at2x)))
fake.send("mpvtk-scale", fake.token({ s = 1 }))

-- ============================================= the themed glow's clip
--
-- The glow is the one decoration that is meant to draw OUTSIDE the box it
-- decorates: a card fills its row's viewport, so a halo clipped to that
-- viewport is chopped back into the hard rectangle the glow exists to
-- replace. It used to buy that by passing no clip at all -- and chrome is
-- drawn BEFORE content (app.build stacks header, then the page), so a card
-- near the top of the page had its halo painted over the header. ASS has no
-- z-order beyond scene order, so nothing downstream could put it back.
--
-- The rule now: out of your own viewport, never out of the page.

local HDR_H = 60

--- A header, a page below it, a carousel inside that, and a tile in the
--- carousel -- the arrangement every library screen has.
local function glow_scene(tile)
    return {
        { id = "hdr", t = "rect", x = 0, y = 0, w = 1280, h = HDR_H,
          fill = "202020" },
        { id = "page", t = "scroll", axis = "y", x = 0, y = HDR_H,
          w = 1280, h = 720 - HDR_H, cw = 1280, ch = 2000 },
        { id = "row", t = "scroll", axis = "x", sc = "page",
          x = 0, y = 70, w = 1280, h = 220, cw = 4000, ch = 220 },
        tile,
    }
end

--- The blurred rectangle, ie. the glow. Nothing else in a scene is blurred.
local function blurred(shapes)
    for _, s in ipairs(shapes) do
        if s.blur then return s end
    end
    return nil
end

fake.send("mpvtk-theme", fake.token({ glow = true }))

local TILE = { id = "tile", t = "rect", sc = "row", x = 10, y = 70,
               w = 140, h = 210, ring = true,
               hover = { bc = "a855f7", bw = 3 } }

local ring = blurred(painted(glow_scene(TILE), function()
    fake.mouse(80, 150)      -- onto the tile
end))
ok(ring ~= nil, "a hovered tile draws a blurred halo under a glow theme")
ok(ring and ring.clip, "the halo is clipped at all",
   "an unclipped halo is what painted over the header")
ok(ring and ring.clip and ring.clip.y1 >= HDR_H,
   "the halo stops at the header",
   ring and ring.clip and ("clip starts at y=" .. tostring(ring.clip.y1)))
ok(ring and ring.clip and ring.clip.y1 < 70,
   "...but still escapes its own row, or it is the box it replaces",
   ring and ring.clip and ("clip starts at y=" .. tostring(ring.clip.y1)))

-- A box glow (themed chrome: hover={glow=true}) sitting DIRECTLY in the page
-- has no inner viewport to escape, so the page is the whole answer.
local BTN = { id = "btn", t = "rect", sc = "page", x = 40, y = 70,
              w = 200, h = 40, fill = "2a1656", radius = 6,
              hover = { fill = "3d2170", glow = true } }
local box = blurred(painted({
    { id = "hdr", t = "rect", x = 0, y = 0, w = 1280, h = HDR_H,
      fill = "202020" },
    { id = "page", t = "scroll", axis = "y", x = 0, y = HDR_H,
      w = 1280, h = 720 - HDR_H, cw = 1280, ch = 2000 },
    BTN,
}, function() fake.mouse(100, 90) end))
ok(box ~= nil, "a hovered themed box draws its halo")
ok(box and box.clip and box.clip.y1 >= HDR_H,
   "the box halo stops at the header too",
   box and box.clip and ("clip starts at y=" .. tostring(box.clip.y1)))

fake.send("mpvtk-theme", fake.token({ glow = false }))

-- =============================== the left button, and who gets to have it
--
-- #669. Clicking the hidden HUD pauses, which is the lua OSC's
-- click-anywhere and this client's long-standing behaviour. A *forced*
-- binding on mbtn_left is also exactly what stops the VO dragging the
-- window with that button, so giving mpv's modality back means not taking
-- the button at all rather than taking it and behaving differently.
--
-- Measured against a real mpv under Xvfb, both ways: a double click
-- delivers mbtn_left, mbtn_left_dbl, mbtn_left. So the two pause toggles
-- cancel and mpv's own MBTN_LEFT_DBL still fullscreens *with* our binding
-- installed -- which is why double-click needs nothing from us in either
-- mode, and why only the single-click binding is conditional.

fake.send("mpvtk-hud", "no")
fake.send("mpvtk-hud", "yes", fake.token({ hide = 4, mode = "hover" }))
ok(fake.log.keybinds["mpvtk_phud_click"] ~= nil,
   "click-to-pause is the default: mbtn_left is taken")

fake.send("mpvtk-hud", "no")
fake.send("mpvtk-hud", "yes",
          fake.token({ hide = 4, mode = "hover", click = false }))
ok(fake.log.keybinds["mpvtk_phud_click"] == nil,
   "mpv modality: mbtn_left is left alone so the VO can drag")

-- The wake key still has to work in that mode, or the HUD becomes
-- unreachable from the keyboard as well as from the left button.
ok(fake.log.keybinds["mpvtk_wake"] ~= nil,
   "the wake key survives mpv modality")

fake.send("mpvtk-hud", "no")
fake.send("mpvtk-hud", "yes",
          fake.token({ hide = 4, mode = "hover", click = true }))
ok(fake.log.keybinds["mpvtk_phud_click"] ~= nil,
   "and it comes back when the setting is turned on again")

-- An older Python side sends no `click` at all. Absent must mean the
-- historical behaviour, not false -- otherwise a version skew silently
-- removes click-to-pause for everyone.
fake.send("mpvtk-hud", "no")
fake.send("mpvtk-hud", "yes", fake.token({ hide = 4 }))
ok(fake.log.keybinds["mpvtk_phud_click"] ~= nil,
   "an absent click option keeps click-to-pause")

fake.send("mpvtk-hud", "no")

-- ----------------- ...and the same answer while the controls are ON SCREEN
--
-- The bug this pins: the setting was honoured only while the HUD was
-- hidden. Once summoned, `mpvtk_mouse` owns mbtn_left / mbtn_left_dbl /
-- mbtn_right, so every one of them reaches the scene handlers instead of
-- the phud binding or mpv's defaults -- and those handlers paused on any
-- bare-video click, swallowed the double click, and swallowed the right
-- click. Reported from hand-testing; nothing here had ever clicked the
-- *picture* with the controls up.

local function hud_up(opts)
    fake.send("mpvtk-hud", "no")
    fake.send("mpvtk-hud", "yes", fake.token(opts))
    fake.observe("mouse-pos", { x = 640, y = 300, hover = true })
    fake.observe("mouse-pos", { x = 640, y = 360, hover = true })
    -- Bars at the edges; the middle of the window is bare video.
    scene({ { id = "hud-topbar", t = "rect", x = 0, y = 0, w = 1280, h = 60 },
            { id = "hud-bar", t = "rect", x = 0, y = 640, w = 1280, h = 80 } })
    repaint()
    fake.mouse(640, 360)
    fake.log.commands = {}
end

local function did(cmd, arg)
    for _, c in ipairs(fake.log.commands) do
        if c[1] == cmd and (arg == nil or c[2] == arg) then return true end
    end
    return false
end

-- #858: a click's pause waits out mpv's double-click window, so the two
-- clicks of a double-click (mbtn_left, mbtn_left_dbl, mbtn_left) never
-- pause playback between them. 300 ms is mpv's default doubleclick-time.
local function past_dbl_window()
    fake.advance(0.31)
    fake.fire_timers()
end

hud_up({ hide = 4, mode = "hover", click = true })
fake.key("mbtn_left")
ok(not did("cycle", "pause"),
   "click-to-pause on: a bare-video click must not pause inside the "
   .. "double-click window (#858)")
past_dbl_window()
ok(did("cycle", "pause"),
   "click-to-pause on: a click on bare video still pauses with the HUD up")

hud_up({ hide = 4, mode = "hover", click = true })
fake.key("mbtn_left")
fake.key("mbtn_left_dbl")
fake.key("mbtn_left")
past_dbl_window()
ok(did("cycle", "fullscreen"),
   "click-to-pause on: a double click full-screens with the HUD up")
ok(not did("cycle", "pause"),
   "click-to-pause on: a double click must not pause at all with the HUD "
   .. "up (#858)")

hud_up({ hide = 4, mode = "hover", click = false })
fake.key("mbtn_left")
ok(not did("cycle", "pause"),
   "mpv modality: a click on bare video must not pause with the HUD up")
ok(did("begin-vo-dragging"),
   "mpv modality: a click on bare video starts a window drag instead")

-- Double click is full screen in BOTH modes -- it is mpv's own default and
-- the only reason it stopped working is that our section took the key.
for _, mode in ipairs({ true, false }) do
    hud_up({ hide = 4, mode = "hover", click = mode })
    fake.key("mbtn_left_dbl")
    ok(did("cycle", "fullscreen"),
       "double click on bare video did not full-screen with the HUD up",
       "click_pauses=" .. tostring(mode))
end

hud_up({ hide = 4, mode = "hover", click = false })
fake.key("mbtn_right")
ok(did("cycle", "pause"),
   "mpv modality: right click on bare video pauses with the HUD up")

hud_up({ hide = 4, mode = "hover", click = true })
fake.key("mbtn_right")
ok(not did("cycle", "pause"),
   "click-to-pause on: right click is not a second way to pause")

-- ...and with the HUD HIDDEN, which is most of playback. A4, and the other
-- half of #737's right-click story.
--
-- `on_rclick`'s bare-video pause requires `state.phud.shown`, and
-- `phud_bind_summon` binds `mbtn_left` when click_pauses is ON and nothing
-- at all when it is off -- so with right-click-to-pause and the bar
-- auto-hidden there was no path to pause by mouse. That used to be covered
-- by mpv's own default, and our pin move took it away: v0.41.0 binds
-- MBTN_RIGHT to `cycle pause`, master binds it to
-- `script-binding select/context-menu` (65a1852ba3), and the flatpak moved
-- to master for an unrelated HDR fix.
hud_engage({ hide = 4, mode = "hover", click = false })
hud_pointer(600, 300)          -- off the controls, onto the picture
fake.reset_events()
hud_wait()
ok(hud_hidden(), "premise: the HUD engaged and then auto-hid")
-- Asserted through the binding rather than `fake.key("mbtn_right")`,
-- because the fake dispatches by binding NAME and cannot model mpv's
-- section stack (fake_mp says so itself) -- `mbtn_right` there reaches the
-- mouse section's handler, while in real mpv a FORCED binding outranks the
-- section. So: the binding must exist while the HUD is hidden, and it must
-- pause.
ok(fake.log.keybinds["mpvtk_phud_rclick"] ~= nil,
   "mpv modality: the right button is bound while the HUD is hidden (A4)")
fake.log.commands = {}
if fake.log.keybinds["mpvtk_phud_rclick"] then
    fake.key("mpvtk_phud_rclick")
end
ok(did("cycle", "pause"),
   "mpv modality: right click pauses with the HUD hidden too (A4)")

-- The control, both ways round: click-to-pause on must not gain a second
-- pause button, and the left button must keep dragging the window in mpv
-- modality rather than pausing.
hud_engage({ hide = 4, mode = "hover", click = true })
hud_pointer(600, 300)
fake.reset_events()
hud_wait()
eq(fake.log.keybinds["mpvtk_phud_rclick"], nil,
   "click-to-pause on: the right button is not taken with the HUD hidden")
fake.log.commands = {}
fake.key("mbtn_right")
ok(not did("cycle", "pause"),
   "click-to-pause on: right click is not a second pause with the HUD hidden")

-- #858 with the HUD hidden: mpvtk_phud_click takes the left button and
-- mpv's own MBTN_LEFT_DBL does the full screen, so the binding only sees
-- the two plain clicks -- the second one, inside the window, is the other
-- half of a double click and must cancel the first one's pause.
fake.log.commands = {}
ok(fake.log.keybinds["mpvtk_phud_click"] ~= nil,
   "premise: click-to-pause on binds the left button with the HUD hidden")
fake.key("mpvtk_phud_click")
ok(not did("cycle", "pause"),
   "hidden HUD: a click must not pause inside the double-click window (#858)")
past_dbl_window()
ok(did("cycle", "pause"),
   "hidden HUD: a single click still pauses once the window has passed")
fake.log.commands = {}
fake.key("mpvtk_phud_click")
fake.advance(0.1)
fake.key("mpvtk_phud_click")
past_dbl_window()
ok(not did("cycle", "pause"),
   "hidden HUD: the two clicks of a double click must not pause (#858)")

-- The deferred pause is a toggle, so it must not fire into a state other
-- than the one it was clicked in (review round D, C2): the HUD gone, the
-- next item, a SPACE that already paused, or a Skip click -- a second
-- click the Skip branches routed around click_pause.
local function armed_click()
    fake.log.props["path"] = "a.mkv"
    fake.log.props["pause"] = false
    hud_up({ hide = 4, mode = "hover", click = true })
    fake.key("mbtn_left")
    ok(not did("cycle", "pause"), "premise: the click's pause is pending")
end

armed_click()
fake.send("mpvtk-hud", "no")
fake.log.commands = {}
past_dbl_window()
ok(not did("cycle", "pause"),
   "a click's pause fired after the HUD disengaged (C2)")

armed_click()
fake.log.props["path"] = "b.mkv"
past_dbl_window()
ok(not did("cycle", "pause"),
   "a click's pause fired into the next item (C2)")

armed_click()
fake.log.props["pause"] = true          -- SPACE paused inside the window
past_dbl_window()
ok(not did("cycle", "pause"),
   "a click's pause un-paused what SPACE had just paused (C2)")

fake.log.props["path"] = "a.mkv"
fake.log.props["pause"] = false
fake.send("mpvtk-hud", "no")
fake.send("mpvtk-hud", "yes", fake.token({ hide = 4, mode = "hover",
                                            click = true }))
fake.send("mpvtk-hud-skip", "Skip Intro")
fake.advance(1)
ok(fake.log.keybinds["mpvtk_phud_click"] ~= nil
   and fake.log.keybinds["mpvtk_skip_enter"] ~= nil,
   "premise: the HUD is hidden and its Skip button is up")
fake.log.commands = {}
fake.key("mpvtk_phud_click")             -- off the button: a pause pends
fake.key("mpvtk_skip_enter")             -- then Skip, inside the window
past_dbl_window()
ok(not did("cycle", "pause"),
   "a click's pause fired after Skip took the second click (C2)")

-- ...and the control: left alone, it still pauses.
armed_click()
past_dbl_window()
ok(did("cycle", "pause"), "a single click on bare video no longer pauses")
fake.log.props["path"] = nil
fake.log.props["pause"] = nil

-- And the release, which the pairing lint also insists on: leaving
-- mpvtk_phud_rclick bound after the HUD disengages would be #737 again
-- with the other button.
fake.send("mpvtk-hud", "no")
eq(fake.log.keybinds["mpvtk_phud_rclick"], nil,
   "the right-button binding is released when the HUD disengages")

-- ------------- ...but "no node" is not "bare video" while something floats
--
-- node_at() answers with clickable SCENE nodes, and a modal's body, a
-- dropdown's popup rows and a context menu are none of those -- so it is
-- nil ON them. on_mouse_down checks all four before its bare-video branch;
-- on_dbl and on_rclick did not, so a double click inside the Playback Info
-- panel full-screened the window under it and a right click paused. Found
-- by the adversarial review, missed by everything above: these tests had
-- never had anything open over the picture.

local MODAL = { id = "dlg", t = "layer", kind = "modal",
                x = 340, y = 200, w = 600, h = 320 }

-- **The real sequence, not one event.** mpv delivers a double click as
-- mbtn_left, mbtn_left_dbl, mbtn_left -- measured, and written down 140
-- lines above this. Firing mbtn_left_dbl alone is what let the first
-- version of these tests pass while three of the four guards were dead:
-- the leading mbtn_left dismisses the dropdown, the context menu and the
-- textbox menu, so on_dbl asking "is one open?" always answered no.
local function dbl()
    fake.key("mbtn_left")
    fake.key("mbtn_left_dbl")
    fake.key("mbtn_left")
end

for _, mode in ipairs({ true, false }) do
    hud_up({ hide = 4, mode = "hover", click = mode })
    scene({ { id = "hud-bar", t = "rect", x = 0, y = 640, w = 1280, h = 80 },
            MODAL })
    repaint()
    fake.log.commands = {}
    dbl()
    ok(not did("cycle", "fullscreen"),
       "double click inside an open modal must not full-screen the window",
       "click_pauses=" .. tostring(mode))
end

hud_up({ hide = 4, mode = "hover", click = false })
scene({ { id = "hud-bar", t = "rect", x = 0, y = 640, w = 1280, h = 80 },
        MODAL })
repaint()
fake.log.commands = {}
fake.key("mbtn_right")
ok(not did("cycle", "pause"),
   "right click inside an open modal must not pause under it")

-- The dropdown popup has the same shape: its rows are popup geometry, not
-- scene nodes, so a double click on the audio-track picker landed here too.
local function dd_open()
    hud_up({ hide = 4, mode = "hover", click = false })
    scene({ { id = "hud-bar", t = "rect", x = 0, y = 640, w = 1280, h = 80 },
            { id = "dd", t = "dropdown", x = 500, y = 300, w = 200, h = 30,
              size = 18, items = { "One", "Two", "Three" }, sel = 0 } })
    repaint()
    click("dd")                      -- open it
    fake.mouse(640, 360)             -- pointer over a popup row
    fake.log.commands = {}
end

dd_open()
dbl()
ok(not did("cycle", "fullscreen"),
   "double click on an open dropdown's row must not full-screen")

-- Re-opened, because dbl() ends in an mbtn_left that closes the popup --
-- the reason the first version of this pair passed for the wrong reason.
dd_open()
fake.key("mbtn_right")
ok(not did("cycle", "pause"),
   "right click on an open dropdown must not pause under it")

-- ------------------------ ...and in a SyncPlay group the pause is Python's
--
-- The renderer pauses locally by default, because `cycle pause` with no
-- round trip keeps click-to-pause from lagging further than the
-- double-click window it already waits out (#858). In a group that
-- is not a pause at all: mpv stops, the group never hears, and the next
-- tick drags this player back. [iw] found it by clicking the video in a
-- group -- the keys had been fixed, the click had not.

hud_up({ hide = 4, mode = "hover", click = true, syncplay = true })
fake.reset_events()
fake.key("mbtn_left")
past_dbl_window()
ok(not did("cycle", "pause"),
   "in a group, a click on bare video must not pause mpv locally")
ok(last_event("pause") ~= nil,
   "...it hands the pause to Python, which knows about the group")

-- ...and out of a group nothing changed: still local, still no round trip.
hud_up({ hide = 4, mode = "hover", click = true })
fake.reset_events()
fake.key("mbtn_left")
past_dbl_window()
ok(did("cycle", "pause"),
   "outside a group the click still pauses locally")
ok(last_event("pause") == nil,
   "...and does not pay for a round trip to Python")

-- The right-click path in mpv modality is the same decision.
hud_up({ hide = 4, mode = "hover", click = false, syncplay = true })
fake.reset_events()
fake.key("mbtn_right")
ok(not did("cycle", "pause"),
   "in a group, right-click in mpv modality must not pause locally")
ok(last_event("pause") ~= nil,
   "...it hands that one over too")

-- The context menu had no test at all, and is the case the dead guard was
-- most obviously written for.
hud_up({ hide = 4, mode = "hover", click = false })
scene({ { id = "hud-bar", t = "rect", x = 0, y = 640, w = 1280, h = 80 },
        { id = "cm", t = "menu", x = 500, y = 260, w = 220, rh = 30,
          size = 18, items = { "Play", "Queue", "Mark Watched" } } })
repaint()
fake.mouse(560, 300)
fake.log.commands = {}
dbl()
ok(not did("cycle", "fullscreen"),
   "double click on an open context menu must not full-screen")

-- ...and the guard must not have cost the thing it guards: with nothing
-- floating, both still do what mpv would.
hud_up({ hide = 4, mode = "hover", click = false })
dbl()
ok(did("cycle", "fullscreen"),
   "with nothing open, double click on bare video still full-screens")
fake.key("mbtn_right")
ok(did("cycle", "pause"),
   "with nothing open, right click on bare video still pauses")

-- A click on a CONTROL is still a click on a control, in either mode --
-- the fall-through must not have eaten the HUD's own buttons. The bar's
-- own background is deliberately NOT a control: pressing the gaps between
-- buttons drags the window, which is what pressing chrome does everywhere
-- and mirrors it pausing there under the other setting.
fake.send("mpvtk-hud", "no")
fake.send("mpvtk-hud", "yes", fake.token({ hide = 4, mode = "hover",
                                           click = false }))
fake.observe("mouse-pos", { x = 640, y = 300, hover = true })
fake.observe("mouse-pos", { x = 640, y = 360, hover = true })
scene({ { id = "hud-bar", t = "rect", x = 0, y = 640, w = 1280, h = 80 },
        { id = "hud-pp", t = "rect", x = 600, y = 660, w = 40, h = 40,
          click = true } })
repaint()
fake.mouse(620, 680)                    -- squarely on the play button
fake.log.commands = {}
fake.key("mbtn_left")
ok(not did("begin-vo-dragging"),
   "a press on a HUD control started a window drag instead of clicking")
ok(not did("cycle", "pause"),
   "a press on a HUD control fell through to the bare-video handler")

-- ...and NOT while the library owns the window. `mpvtk_mouse` is enabled
-- in browse mode too, so an unguarded fall-through would make a
-- double-click on empty library background toggle full screen -- which is
-- what the phud test on the fullscreen branch is actually protecting.
fake.send("mpvtk-hud", "no")
fake.send("mpvtk-active", "yes")
scene({ { id = "tile", t = "rect", x = 10, y = 10, w = 100, h = 100,
          click = true } })
repaint()
fake.mouse(640, 400)                    -- empty page background
fake.log.commands = {}
fake.key("mbtn_left_dbl")
ok(not did("cycle", "fullscreen"),
   "double-clicking empty library background toggled full screen")
fake.send("mpvtk-active", "no")

-- ------------- and the state NONE of the three fall-throughs can answer
--
-- All three of them -- click, double click and right click on bare video --
-- open with `state.phud.mode and state.phud.shown`, and `phud.mode` is only
-- ever true under `osc_style` mpvtk. Give the window to a lua OSC and the
-- mode never comes on, so with `mpvtk_mouse` still enabled every button
-- reaches a handler that has no branch for it and stops there: the picture
-- is unreachable by mouse and mpv's own bindings never see the key.
--
-- That is #724 / #726, and the repair is one level up -- the app sends
-- `mpvtk-active no` so the sections drop to priority -1 and mpv wins the
-- mouse (asserted above, and `tests/test_classic_osc_mouse.py` pins that the
-- app actually sends it on the transitions a video goes through). What THIS
-- pins is why that is load-bearing rather than tidy, and it is the case a
-- fixture cannot reach if `phud.mode` is set for it: with the mode off, the
-- fall-throughs are dead code and their absence is silent.
fake.send("mpvtk-hud", "no")
fake.send("mpvtk-active", "yes")
scene({})                               -- bare video, no node anywhere
repaint()
fake.mouse(640, 360)
fake.reset_events()
fake.send("mpvtk-debug", fake.token({ cmd = "state" }))
ok((last_event("debug_state") or {}).phud_mode ~= true,
   "the no-HUD case was set up with HUD mode ON, so it proves nothing")
-- One button per log. `did` scans everything recorded since the last
-- reset, so sharing a log lets a left click that wrongly paused answer the
-- RIGHT click's assertion too -- three assertions, one of them measuring
-- the others. Measured: it happens.
fake.log.commands = {}
fake.key("mbtn_left")
ok(not did("cycle", "pause"),
   "with no HUD mode a bare-video click reached the pause fall-through")
fake.log.commands = {}
fake.key("mbtn_right")
ok(not did("cycle", "pause"),
   "with no HUD mode a bare-video right click reached the fall-through")
fake.log.commands = {}
fake.key("mbtn_left_dbl")
ok(not did("cycle", "fullscreen"),
   "with no HUD mode a bare-video double click reached the fall-through")
fake.send("mpvtk-active", "no")

-- ================================================ HUD nav + seek bar

-- Leave HUD mode with a known syncplay answer: `pause_now` hands the
-- pause to Python inside a group and does it locally otherwise, and the
-- flag survives until the next engage.
fake.send("mpvtk-hud", "yes",
          fake.token({ hide = 4, mode = "hover", syncplay = false }))
fake.send("mpvtk-hud", "no")
fake.send("mpvtk-active", "yes")

-- Coming DOWN off the full-width seek bar, spatial nav lands on whichever
-- control in the row is nearest the x it came from -- and which one that
-- is changes with the window width, because the chapter and seek buttons
-- appear and disappear with it. A row may name the control the arrow
-- actually meant.
-- The bar spans 100..1180, so the x an arrow leaves it with is 640.
-- `near` is centred on exactly that and `pp` is nowhere near it: without
-- the gravity, distance alone picks `near` -- which is the point, because
-- a version of this row where the play button happens to sit under the
-- middle proves nothing at all.
local function hudrow()
    scene({
        { id = "bar", t = "slider", x = 100, y = 600, w = 1080, h = 26,
          min = 0, max = 600, value = 0, aadj = true, ctx = true },
        { id = "far", t = "rect", x = 300, y = 660, w = 40, h = 40,
          click = true, ctx = true },
        { id = "near", t = "rect", x = 620, y = 660, w = 40, h = 40,
          click = true, ctx = true },
        { id = "pp", t = "rect", x = 900, y = 660, w = 40, h = 40,
          click = true, ctx = true, grav = true },
    })
end

--- Which node has spatial focus, read the way the rest of this file does:
--- MENU opens the focused node's context menu and the event names it.
local function focused()
    fake.reset_events()
    navkey("MENU")
    local e = last_event("context")
    return e and e.id or nil
end

hudrow()
fake.send("mpvtk-focus", fake.token({ id = "bar" }))
navkey("DOWN")
eq(focused(), "pp", "DOWN off the bar ignored the row's gravity")

-- ...and gravity is VERTICAL only. Two presses, because the honest test
-- is the one that steps TOWARD the gravity node: leaving it can be
-- satisfied by ordinary distance, but arriving has to stop at `near`
-- rather than being pulled past it to `pp`. (The leaving direction is
-- kept as well -- it is the one a user notices.)
navkey("LEFT")
eq(focused(), "near", "gravity swallowed a sideways step away from it")
navkey("LEFT")
eq(focused(), "far", "...and the step after that")
navkey("RIGHT")
eq(focused(), "near", "a sideways step was pulled past its neighbour to "
                      .. "the gravity node")

-- Select on an always-adjust bar with no scrub pending. Adjust mode is
-- not a gesture -- the bar is live the moment it is focused -- so a
-- commit here seeks to where playback already is. It means play/pause.
hudrow()
fake.send("mpvtk-focus", fake.token({ id = "bar" }))
fake.reset_events()
fake.log.commands = {}
navkey("ENTER")
eq(last_event("commit"), nil, "Select on an untouched seek bar seeked")
local cycled = false
for _, c in ipairs(fake.log.commands) do
    if c[1] == "cycle" and c[2] == "pause" then cycled = true end
end
ok(cycled, "Select on an untouched seek bar did not play/pause")

-- ...but once something IS pending, Select accepts it. That half is the
-- whole point of the bar and must not regress.
navkey("RIGHT")                        -- scrub: a gesture is now in flight
fake.reset_events()
navkey("ENTER")
local done = last_event("commit")
eq(done and done.id, "bar", "Select did not accept a pending seek")


-- ========================================================== game controller

-- The whole point of the mpvtk-gamepad message: these bindings are NOT nav
-- keys and must not share their lifecycle. NAV_KEYS is torn down by
-- ui_suspend the moment a video starts, because playback wants the arrows
-- back -- which is where the first version of this lived, and why every
-- button on the pad went dead as soon as anything played.
fake.send("mpvtk-active", "yes")
fake.send("mpvtk-gamepad", fake.token({
    { "GAMEPAD_DPAD_UP", "key", "UP", 0.15 },
    { "GAMEPAD_ACTION_DOWN", "key", "ENTER", 0 },
    { "GAMEPAD_ACTION_RIGHT", "key", "ESC", 0 },
    { "GAMEPAD_START", "nav", "menu", 0 },
    { "GAMEPAD_RIGHT_STICK_LEFT", "seek", "left", 0.4 },
}))
ok(fake.log.keybinds["mpvtk_gp_GAMEPAD_DPAD_UP"] ~= nil,
   "the pushed table did not bind the d-pad")

-- Remappable by the user's own input.conf, which is the whole answer to
-- "how do I change what a button does" -- and is true only because these
-- are NON-forced. A forced binding would have to be disabled first.
eq(fake.log.forced["mpvtk_gp_GAMEPAD_DPAD_UP"], false,
   "gamepad bindings were forced, so input.conf could not override them")

-- Browse: the button is a synthetic keypress, so whatever owns the keyboard
-- right now answers it and the pad needs to know about none of them.
fake.log.commands = {}
fake.advance(1)
fake.key("mpvtk_gp_GAMEPAD_DPAD_UP")
local pressed = nil
for _, c in ipairs(fake.log.commands) do
    if c[1] == "keypress" then pressed = c[2] end
end
eq(pressed, "UP", "the d-pad did not press the keyboard key it stands for")

-- Now play something. The nav keys go, as they must...
fake.send("mpvtk-active", "no")
fake.send("mpvtk-hud", "yes", fake.token({ hide = 4, mode = "hover" }))
eq(fake.log.keybinds["mpvtk_nav_UP"], nil,
   "playback left the browser's arrow binding in place")
-- ...and the controller stays, because it has a second stick and does not
-- need to give the first one back.
ok(fake.log.keybinds["mpvtk_gp_GAMEPAD_DPAD_UP"] ~= nil,
   "playback tore down the gamepad bindings with the nav keys")

-- With the bar hidden the left stick WAKES the HUD rather than being
-- delivered: with hud_grab_keys off only the wake key is bound, so a
-- keypress would fall through to mpv's own arrows and the left stick would
-- seek. Seeking is the right stick's job.
fake.log.commands = {}
fake.advance(1)
fake.key("mpvtk_gp_GAMEPAD_DPAD_UP")
local fellthrough = false
for _, c in ipairs(fake.log.commands) do
    if c[1] == "keypress" then fellthrough = true end
end
ok(not fellthrough,
   "the left stick fell through to mpv's arrows over a hidden HUD")
-- ...and it WOKE the bar. Asserting only the absence of a keypress cannot
-- tell "drives the UI" from "swallowed the press", and swallowing it is
-- the likelier bug -- so the negative alone guards the headline behaviour
-- of the whole asymmetric-stick design with a message that would lie.
eq(fake.log.props["user-data/mpvtk/active"], true,
   "the left stick swallowed the press instead of waking the HUD")

-- A pointer summon with hud_grab_keys off leaves the arrows to mpv on
-- purpose, so the bar is SHOWN while the renderer holds no nav keys --
-- `shown` is not the same question as "the UI has the keyboard". Asking
-- only `shown` sent the stick to mpv's arrows over a visible HUD.
fake.send("mpvtk-hud", "no")
fake.send("mpvtk-hud", "yes", fake.token({ hide = 4, mode = "hover" }))
fake.observe("mouse-pos", { x = 600, y = 300, hover = true })
fake.observe("mouse-pos", { x = 600, y = 312, hover = true })   -- summons
ok(fake.log.keybinds["mpvtk_nav_UP"] == nil,
   "the mouse summon took the arrows, so this case cannot be tested")
fake.log.commands = {}
fake.advance(1)
fake.key("mpvtk_gp_GAMEPAD_DPAD_UP")
local seeped = false
for _, c in ipairs(fake.log.commands) do
    if c[1] == "keypress" then seeped = true end
end
ok(not seeped,
   "over a MOUSE-summoned HUD the left stick reached mpv's own arrows")
ok(fake.log.keybinds["mpvtk_nav_UP"] ~= nil,
   "the pad did not take the keyboard from the pointer")
fake.send("mpvtk-hud", "no")
fake.send("mpvtk-hud", "yes", fake.token({ hide = 4, mode = "hover" }))

-- The right stick asks Python, because the distance is the user's own
-- input.conf number and the seek has to be one a SyncPlay group hears
-- about -- neither of which a `seek 5` from here would be.
fake.reset_events()
fake.advance(1)
fake.key("mpvtk_gp_GAMEPAD_RIGHT_STICK_LEFT")
local sk = last_event("gpseek")
eq(sk and sk.dir, "left", "the right stick did not ask Python to seek")

-- START is a 'nav', not a keypress: the MENU *key* is a browser nav
-- binding, so over a playing video it is bound to nothing at all and a
-- keypress would go nowhere.
fake.reset_events()
fake.key("mpvtk_gp_GAMEPAD_START")
local nv = last_event("gpnav")
eq(nv and nv.a, "menu", "Start did not reach the remote-control ladder")

-- Over a showing Skip Intro button, confirm SKIPS -- it does not summon
-- the bar. The keyboard's ENTER and the remote's Select both did this
-- already; the pad had its own copy of the summon and only that, so A did
-- the one thing the button on screen said it would not.
-- Re-engage first: the direction press above SUMMONED the bar, and the
-- skip button is only an offer while it is down.
fake.send("mpvtk-hud", "no")
fake.send("mpvtk-hud", "yes", fake.token({ hide = 4, mode = "hover" }))
fake.send("mpvtk-hud-skip", "Skip Intro")
fake.advance(1)
fake.reset_events()
fake.key("mpvtk_gp_GAMEPAD_ACTION_DOWN")
ok(last_event("hudskip") ~= nil, "A over the Skip button summoned instead")

-- ...and a DIRECTION over the same button still brings the bar up, which
-- is the way back to the rest of the controls.
fake.send("mpvtk-hud", "no")
fake.send("mpvtk-hud", "yes", fake.token({ hide = 4, mode = "hover" }))
fake.send("mpvtk-hud-skip", "Skip Intro")
fake.advance(1)
fake.reset_events()
fake.key("mpvtk_gp_GAMEPAD_DPAD_UP")
eq(last_event("hudskip"), nil, "a direction accepted the skip")
eq(fake.log.props["user-data/mpvtk/active"], true,
   "a direction over the Skip button did not bring the bar up")
fake.send("mpvtk-hud-skip", "")

-- ============================================ #737: the leaked skip click
--
-- Reported as "right click to pause causes the UI to become unresponsive":
-- after a couple of videos no mouse click reaches the UI at all, the
-- keyboard still works, and quitting playback does not clear it. Only with
-- right-click-to-pause -- "switching back to left click to pause this
-- behavior never occurs".
--
-- That is exactly the shape of a forced binding nobody released.
-- `phud_skip_bind` takes `mbtn_left` for the Skip button **only when
-- click_pauses is off** (with it on, `mpvtk_phud_click` already owns the
-- button), and `phud_skip_unbind` released only the ENTER half. So every
-- skip segment left another `mpvtk_skip_click` behind, and once the button
-- is down that handler's else-branch runs `begin-vo-dragging` for every
-- click -- which is a UI that ignores the mouse and a window that drags.
fake.send("mpvtk-hud", "no")
fake.send("mpvtk-hud", "yes",
          fake.token({ hide = 4, mode = "hover", click = false }))
fake.send("mpvtk-hud-skip", "Skip Intro")
fake.advance(1)
ok(fake.log.keybinds["mpvtk_skip_click"] ~= nil,
   "the premise: right-click mode takes mbtn_left while the button is up")
fake.send("mpvtk-hud-skip", "")
ok(fake.log.keybinds["mpvtk_skip_click"] == nil,
   "the Skip button gives mbtn_left back when it hides (#737)")

-- And it must survive the loop that the report describes: several videos,
-- each with a skip segment. One release that only works the first time
-- would still strand the button.
for i = 1, 3 do
    fake.send("mpvtk-hud", "no")
    fake.send("mpvtk-hud", "yes",
              fake.token({ hide = 4, mode = "hover", click = false }))
    fake.send("mpvtk-hud-skip", "Skip Intro")
    fake.advance(1)
    fake.send("mpvtk-hud-skip", "")
    if fake.log.keybinds["mpvtk_skip_click"] ~= nil then
        ok(false, "mbtn_left was still bound after skip cycle " .. i)
        break
    end
end
ok(fake.log.keybinds["mpvtk_skip_click"] == nil,
   "three skip segments in a row leave nothing bound")

-- The control: with click-to-pause ON, the button is owned by
-- mpvtk_phud_click and this binding is never taken in the first place.
fake.send("mpvtk-hud", "no")
fake.send("mpvtk-hud", "yes", fake.token({ hide = 4, mode = "hover" }))
fake.send("mpvtk-hud-skip", "Skip Intro")
fake.advance(1)
eq(fake.log.keybinds["mpvtk_skip_click"], nil,
   "left-click-to-pause never takes the second binding")
fake.send("mpvtk-hud-skip", "")
fake.send("mpvtk-hud", "no")

-- Auto-repeat. mpv repeats a held key at --input-ar-rate -- 40 a second by
-- default -- which on a stick is forty library rows a second and is not
-- something anybody can aim. Held controls are thinned to their own rate.
--
-- Each block counts from a RESET, not cumulatively: "3" as a running total
-- of a limit that let one through reads exactly like a limit that let three
-- through, and the failure message would be lying either way.
local function seeks_sent()
    local n = 0
    for _, e in ipairs(fake.log.events) do
        if type(e) == "table" and e.t == "gpseek" then n = n + 1 end
    end
    return n
end

fake.advance(1)
fake.reset_events()
fake.key("mpvtk_gp_GAMEPAD_RIGHT_STICK_LEFT")           -- lands
fake.key("mpvtk_gp_GAMEPAD_RIGHT_STICK_LEFT", { event = "repeat" })
fake.key("mpvtk_gp_GAMEPAD_RIGHT_STICK_LEFT", { event = "repeat" })
eq(seeks_sent(), 1, "a held stick fired every repeat mpv sent")

-- ...and it is a THINNING, not a lockout: past the interval it fires again.
fake.advance(1)
fake.reset_events()
fake.key("mpvtk_gp_GAMEPAD_RIGHT_STICK_LEFT", { event = "repeat" })
eq(seeks_sent(), 1, "the stick stayed muted after waiting out the interval")

-- An analog axis resting on its threshold chatters across it, and each
-- crossing arrives as a fresh PRESS rather than a repeat -- so limiting
-- only the events mpv marks as repeats would leave the sticks as bad as
-- they were.
fake.advance(1)
fake.reset_events()
fake.key("mpvtk_gp_GAMEPAD_RIGHT_STICK_LEFT")
fake.key("mpvtk_gp_GAMEPAD_RIGHT_STICK_LEFT")
fake.key("mpvtk_gp_GAMEPAD_RIGHT_STICK_LEFT")
eq(seeks_sent(), 1, "stick chatter was delivered press for press")

-- A release is not an action. With `complex` bindings mpv reports it, and
-- acting on it would double every press.
fake.advance(1)
fake.reset_events()
fake.key("mpvtk_gp_GAMEPAD_RIGHT_STICK_LEFT", { event = "up" })
eq(seeks_sent(), 0, "letting go of the stick counted as a seek")

-- Confirm does not repeat AT ALL, and that is mpv's flag rather than a
-- rate: holding a button is not a request to press it again, and an
-- auto-repeating Select activates whatever it lands on over and over.
eq(fake.log.keyopts["mpvtk_gp_GAMEPAD_ACTION_DOWN"].repeatable, false,
   "the confirm button was left auto-repeating")
eq(fake.log.keyopts["mpvtk_gp_GAMEPAD_DPAD_UP"].repeatable, true,
   "the d-pad cannot be held to scroll")
-- ...and a rate of 0 must not become a rate limit, or a double press of
-- Select would be swallowed.
fake.log.commands = {}
fake.key("mpvtk_gp_GAMEPAD_ACTION_DOWN")
fake.key("mpvtk_gp_GAMEPAD_ACTION_DOWN")
local enters = 0
for _, c in ipairs(fake.log.commands) do
    if c[1] == "keypress" and c[2] == "ENTER" then enters = enters + 1 end
end
eq(enters, 2, "a second press of Select was swallowed as a repeat")

-- Re-pushing rebinds, which is what makes the confirm/back swap apply
-- without a restart. The keys that LEAVE the table have to go with it, or
-- the old meaning survives underneath the new one.
fake.send("mpvtk-gamepad", fake.token({
    { "GAMEPAD_ACTION_RIGHT", "key", "ENTER", 0 },
}))
eq(fake.log.keybinds["mpvtk_gp_GAMEPAD_DPAD_UP"], nil,
   "a re-push left a binding the new table does not have")
fake.log.commands = {}
fake.advance(1)
fake.key("mpvtk_gp_GAMEPAD_ACTION_RIGHT")
local swapped = nil
for _, c in ipairs(fake.log.commands) do
    if c[1] == "keypress" then swapped = c[2] end
end
eq(swapped, "ENTER", "the re-pushed table kept the old meaning of the key")
-- ...and it is bound for the mpv key the table names. Every other log
-- here is keyed by BINDING NAME, which the renderer derives from the key
-- itself -- so a renderer that bound one fixed key under all the right
-- names would satisfy the whole suite, and the confirm/back swap is
-- nothing but a change of which key carries which meaning.
eq(fake.log.keykeys["mpvtk_gp_GAMEPAD_ACTION_RIGHT"], "GAMEPAD_ACTION_RIGHT",
   "the binding was made for a different key than the table named")

-- Malformed rows are skipped rather than binding something that errors on
-- press. This arrives from another process, so "cannot happen" is not a
-- property of this file.
fake.send("mpvtk-gamepad", fake.token({
    { "GAMEPAD_ACTION_UP" }, { 1, 2, 3 }, "nonsense",
    { "GAMEPAD_BACK", "key", "ESC", 0 },
}))
eq(fake.log.keybinds["mpvtk_gp_GAMEPAD_ACTION_UP"], nil,
   "a row with no kind was bound anyway")
ok(fake.log.keybinds["mpvtk_gp_GAMEPAD_BACK"] ~= nil,
   "a bad row stopped the good ones after it being bound")

-- #880: pad Back is its own kind. It is ESC only where a layer of ours
-- holds ESC and peels it; anywhere else it is the player's `padback`, which
-- never leaves fullscreen (owner: at the library root it only goes back).
-- A block of its own: this chunk is at LuaJIT's 200-local ceiling.
do
local function pad_back()
    fake.reset_events()
    fake.log.commands = {}
    fake.advance(1)
    fake.key("mpvtk_gp_GAMEPAD_ACTION_RIGHT")
    local esc = false
    for _, c in ipairs(fake.log.commands) do
        if c[1] == "keypress" and c[2] == "ESC" then esc = true end
    end
    local verb = last_event("gpnav")
    return esc, verb and verb.a
end
fake.send("mpvtk-gamepad", fake.token({
    { "GAMEPAD_ACTION_RIGHT", "back", "ESC", 0 },
}))
fake.send("mpvtk-hud", "no")
fake.send("mpvtk-active", "yes")
scene({})
local esc, verb = pad_back()
ok(not esc, "pad Back in the library pressed ESC, which leaves fullscreen")
eq(verb, "padback", "pad Back in the library did not reach the player")
scene({ { id = "dlg", t = "layer", kind = "modal", mod = true,
          x = 340, y = 200, w = 600, h = 320 } })
esc, verb = pad_back()
ok(esc, "pad Back over an open dialog did not dismiss it with ESC")
eq(verb, nil, "pad Back over an open dialog also went to the player")
scene({})
fake.send("mpvtk-active", "no")
fake.send("mpvtk-hud", "yes", fake.token({ hide = 4, mode = "hover" }))
esc, verb = pad_back()
ok(not esc, "pad Back over a film with the bar hidden pressed ESC")
eq(verb, "padback", "pad Back over a film did not reach the player")
fake.send("mpvtk-hud-summon", "nav")
fake.advance(0.1)
esc, verb = pad_back()
ok(esc, "pad Back over a shown bar did not peel it with ESC")
eq(verb, nil, "pad Back over a shown bar also went to the player")
fake.send("mpvtk-hud", "no")
end

-- #881: a slider with a step schedule steps in its own units, growing the
-- longer one direction is held; one without keeps the 5% step.
do
local SCHED = { steps = { { 0, 5 }, { 1.2, 10 }, { 2.5, 30 }, { 4, 60 },
                          { 6, 300 } }, gap = 0.6, every = 0.12 }
local function bar(id, sched)
    fake.send("mpvtk-active", "yes")
    scene({ { id = id, t = "slider", x = 100, y = 600, w = 1080, h = 26,
              min = 0, max = 7200, value = 1000, aadj = true, ctx = true,
              sched = sched } })
    fake.send("mpvtk-focus", fake.token({ id = id }))
end
local last = 1000
--- The step one RIGHT made, after `dt` seconds; nil if it made none.
local function step(dt)
    fake.advance(dt)
    fake.reset_events()
    navkey("RIGHT")
    fake.advance(0.2)
    fake.fire_timers()
    local e = last_event("change")
    if not e then return nil end
    local moved = e.value - last
    last = e.value
    return moved
end
bar("sk", SCHED)
eq(step(1), 5, "one tap on the seek bar did not step 5 s")
local held = {}
for _ = 1, 30 do held[#held + 1] = step(0) end   -- 0.2 s apart: held
-- held[n] is pressed 0.2 * n s into the streak
eq(held[7], 10, "held past 1.2 s, the step did not grow to 10 s")
eq(held[30], 300, "held past 6 s, the step did not grow to 300 s")
eq(step(0.7), 5, "a 0.6 s pause did not start the schedule over")
fake.advance(0.7)
fake.reset_events()
navkey("RIGHT")
fake.advance(0.05)
navkey("RIGHT")                       -- inside 0.12 s of the one before
fake.advance(0.2)
fake.fire_timers()
local e = last_event("change")
eq(e and e.value - last, 5, "a step inside 0.12 s was not dropped")
last = 1000
bar("plain", nil)
eq(step(1), 360, "a slider without a schedule lost its 5% step")
fake.send("mpvtk-active", "no")
end

-- Leave the renderer browsing for the teardown block below.
fake.send("mpvtk-gamepad", fake.token({}))
fake.send("mpvtk-hud", "no")
fake.send("mpvtk-active", "yes")

-- ------------------------------------------------- force on a dropdown

-- `force` means "the scene's value wins over the renderer's own", and the
-- renderer keeps a selection per dropdown across scene pushes. There was no
-- coverage of the pair at all, and the gap hid a real bug: dd_state ran the
-- force reset from the DRAW, so the frame after a click redrew the label as
-- the pre-click option -- every time, not in a race -- until the app pushed
-- a scene agreeing. The textbox and the slider both guard their force reset
-- against an in-flight gesture; the dropdown did not.

--- A dropdown's renderer-local selection, after actually painting.
---
--- The paint is the point: `dd_state` materializes from the draw, so a
--- scene push alone leaves nothing to read -- and the draw is also where
--- the bug lived, so a helper that skipped it could not see it.
local function dd_sel(id)
    fake.advance(0.1)
    fake.fire_timers()
    fake.reset_events()
    fake.send("mpvtk-debug", fake.token({ cmd = "state" }))
    local dd = (last_event("debug_state") or {}).dropdowns or {}
    return dd[id] and dd[id].sel
end

local function forced_dd(sel)
    scene({ { id = "fdd", t = "dropdown", x = 40, y = 40, w = 200, h = 30,
              size = 18, items = { "Any", "English", "German" },
              sel = sel, force = true } })
end

forced_dd(0)
eq(dd_sel("fdd"), 0, "the forced dropdown did not take the scene's value")

click("fdd")                            -- open the popup
fake.send("mpvtk-debug", fake.token({ cmd = "popup", index = 1 }))
-- Read the event BEFORE dd_sel, which resets the log to find its own reply.
eq((last_event("select") or {}).index, 1, "the app was not told")
eq(dd_sel("fdd"), 1, "the click did not move the selection")

-- The frame before the app has answered. This is the bug: it runs from the
-- draw, so an unguarded force put the label back to "Any" immediately.
fake.advance(0.1)
fake.fire_timers()
eq(dd_sel("fdd"), 1, "the selection snapped back before the app answered")

-- ...and so does a scene push that still carries the old value, which is
-- any unrelated repaint landing in the same window (a poller, the filter
-- panel's own match-count spinner).
forced_dd(0)
eq(dd_sel("fdd"), 1, "a stale repaint reverted the click")

-- The app agrees: the gesture ends and the scene is authoritative again.
forced_dd(1)
eq(dd_sel("fdd"), 1, "the agreed value was lost")

-- ...which is what makes THIS work -- the case force exists for. Clear All
-- empties the filters and re-queries; without force the picker went on
-- showing the language the user just cleared.
forced_dd(0)
eq(dd_sel("fdd"), 0, "the scene could not move the picker back to Any")

-- An answer that is neither the old value nor the picked one still ends the
-- gesture, or a rejected selection would be shown as accepted forever.
click("fdd")
fake.send("mpvtk-debug", fake.token({ cmd = "popup", index = 1 }))
eq(dd_sel("fdd"), 1, "sanity: the click moved it")
forced_dd(2)
eq(dd_sel("fdd"), 2, "a third answer did not end the gesture")

-- A REFUSAL that keeps the original value is an answer too, but it looks
-- exactly like a stale repaint (same `sel` as when the pick began). So the
-- app says it with `ack`: a value it changes when it answers "no". A push
-- with the old value and the SAME ack is still a stale repaint; a new ack
-- ends the gesture and the scene's value wins. The server switcher's failed
-- reconnect is the case: without it the refused server stayed drawn as
-- chosen over the offline library.
local function acked_dd(sel, ack)
    scene({ { id = "adh", t = "dropdown", x = 40, y = 40, w = 200, h = 30,
              size = 18, items = { "Home", "Offline" },
              sel = sel, force = true, ack = ack } })
end
acked_dd(1, 0)
eq(dd_sel("adh"), 1, "sanity: the scene's value")
for round = 1, 3 do                     -- a refusal must work every time
    click("adh")
    fake.send("mpvtk-debug", fake.token({ cmd = "popup", index = 0 }))
    eq(dd_sel("adh"), 0, "sanity: the pick moved it")
    acked_dd(1, round - 1)              -- a repaint before the answer
    eq(dd_sel("adh"), 0, "a repaint with the same ack reverted the pick")
    acked_dd(1, round)                  -- the app says no
    eq(dd_sel("adh"), 1, "a refusal (same value, new ack) left the "
                         .. "refused choice drawn")
end

-- Without force the renderer keeps its own selection, which is the
-- behaviour every unforced dropdown relies on.
scene({ { id = "udd", t = "dropdown", x = 40, y = 40, w = 200, h = 30,
          size = 18, items = { "Any", "English" }, sel = 0 } })
click("udd")
fake.send("mpvtk-debug", fake.token({ cmd = "popup", index = 1 }))
scene({ { id = "udd", t = "dropdown", x = 40, y = 40, w = 200, h = 30,
          size = 18, items = { "Any", "English" }, sel = 0 } })
eq(dd_sel("udd"), 1, "an unforced dropdown was reset by a scene push")

-- ================================================== the ASS z order

-- "Custom OSC" is the one style where the library has to outrank another
-- script's ASS. uosc draws its whole self, idle screen included, at
-- z=2000, so at our default 0 even an opaque full-window fill leaves its
-- "Drop files or URLs to play here" on screen. Everyone else keeps 0,
-- because 2000 is also mpv's console with a selectable list up. See the
-- mpvtk-z handler in renderer.lua.

scene({ vscroll("zorder", 100, 200) })
eq(fake.osd.z, 0, "the renderer did not start at the neutral z order")

-- advance() first: the handler asks for a repaint through request_render,
-- which is rate-limited, so the timer is not due until the clock moves.
fake.send("mpvtk-z", "yes")
fake.advance(1)
fake.fire_timers()
eq(fake.osd.z, 3000, "mpvtk-z yes left us under uosc's 2000")

fake.send("mpvtk-z", "no")
fake.advance(1)
fake.fire_timers()
eq(fake.osd.z, 0, "mpvtk-z no did not put the z order back")

-- ================================================ the configurable Select key

-- #717: ENTER was hardcoded here while `ui_select_key` moved the gamepad
-- and the remote, so a remap left the keyboard behind. It is a REPLACEMENT,
-- not an alias [iw] -- yielding ENTER back to mpv is the whole request --
-- so every assertion below has a negative half.

fake.send("mpvtk-hud", "no")
fake.send("mpvtk-active", "yes")
fake.send("mpvtk-keys", fake.token({ keys = {} }))

ok(fake.log.keybinds["mpvtk_nav_ENTER"] ~= nil,
   "sanity: browse does not hold ENTER to begin with")

fake.send("mpvtk-select-key", "k")
ok(fake.log.keybinds["mpvtk_nav_k"] ~= nil,
   "the configured key was never bound")
ok(fake.log.keybinds["mpvtk_nav_ENTER"] == nil,
   "ENTER was not yielded -- the setting is an alias, not a replacement")
eq(fake.log.keykeys["mpvtk_nav_k"], "k",
   "the binding was made under the wrong key name")

-- ...and it ACTIVATES. A binding that exists and does nothing is the
-- failure this whole item is about.
scene({ tile("sel1", 0, 0), tile("sel2", 0, 100) })
fake.key("mpvtk_nav_DOWN")
fake.reset_events()
fake.key("mpvtk_nav_k")
ok(last_event("click") ~= nil, "the configured key did not activate focus")

-- The claim table has to move with it, and the invariant it protects is
-- the comment above `keyclaim.nav_names`: a claimed key OUTSIDE the nav
-- set needs a binding of its own. ENTER is now outside it.
fake.send("mpvtk-keys", fake.token({ keys = { "ENTER" } }))
ok(fake.log.keybinds["mpvtk_key_ENTER"] ~= nil,
   "a page claiming ENTER got no binding: nav_names still calls it a nav key")
-- No focus ring while the claim is tested: a ring outranks a claim (see
-- `keyclaim.take`), so leaving the one the activation test just raised
-- would prove nothing about the binding.
scene({})
fake.reset_events()
fake.key("mpvtk_key_ENTER")
local claimed = last_event("key")
eq(claimed and claimed.key, "ENTER", "the claimed ENTER was not delivered")

-- The symmetric half, which is the one a rebuild that only ADDS would
-- fail: the select key is inside the set, so claiming it must NOT add a
-- second binding on top of the nav one. Two bindings for one press is
-- two events.
fake.send("mpvtk-keys", fake.token({ keys = { "k" } }))
ok(fake.log.keybinds["mpvtk_key_k"] == nil,
   "claiming the select key bound it twice")

-- A claim held ACROSS the move is the case no single-direction rebuild
-- covers: `mpvtk_key_j` is live, and then j becomes the select key.
fake.send("mpvtk-keys", fake.token({ keys = { "j" } }))
ok(fake.log.keybinds["mpvtk_key_j"] ~= nil, "sanity: the claim on j is live")
fake.send("mpvtk-select-key", "j")
ok(fake.log.keybinds["mpvtk_key_j"] == nil,
   "the claim binding survived the move, so j now fires twice")
ok(fake.log.keybinds["mpvtk_nav_j"] ~= nil, "j did not become the nav binding")
ok(fake.log.keybinds["mpvtk_nav_k"] == nil, "the previous select key was left bound")
fake.send("mpvtk-keys", fake.token({ keys = {} }))

-- A FOCUS RING must not silently eat every claim.
--
-- `keyclaim.take` refused all claims while a ring was up, for a reason that
-- is only about the arrows: without it DOWN moves the ring into the reader's
-- own bottom bar and RIGHT then turns the page instead of stepping to the
-- next button. SPACE is not an arrow, and refusing a claim on it does not
-- fall back to anything -- under `browse_block_keys` a refused claim is
-- SWALLOWED, so raising the ring killed pause for music with no way back
-- from the keyboard (only a mouse press drops a ring).
--
-- DOWN is claimed only AFTER the ring is up, deliberately: claiming it first
-- means the claim answers the very press meant to raise the ring, and the
-- test then proves nothing about either half.
fake.send("mpvtk-keys", fake.token({ keys = { "SPACE" } }))
scene({ tile("ring1", 0, 0), tile("ring2", 0, 100) })
fake.key("mpvtk_nav_DOWN")            -- raise the ring
fake.reset_events()
fake.key("mpvtk_key_SPACE")
local held = last_event("key")
eq(held and held.key, "SPACE",
   "a focus ring swallowed a claim on a key it does not use")

-- ...and the half the refusal exists for is unchanged: a claim on a key the
-- ring DOES use still loses to it, or the ring can never leave the control
-- it landed on.
fake.send("mpvtk-keys", fake.token({ keys = { "SPACE", "DOWN" } }))
fake.reset_events()
fake.key("mpvtk_nav_DOWN")
ok(last_event("key") == nil,
   "a claim on DOWN outranked the focus ring, so the ring cannot move")
fake.send("mpvtk-keys", fake.token({ keys = {} }))

-- It survives the playback round trip, because `bind_nav_keys` runs again
-- on every resume and would otherwise put ENTER back.
fake.send("mpvtk-active", "no")
eq(fake.log.keybinds["mpvtk_nav_j"], nil, "playback kept the select key")
fake.send("mpvtk-active", "yes")
ok(fake.log.keybinds["mpvtk_nav_j"] ~= nil, "browse resumed without the select key")
ok(fake.log.keybinds["mpvtk_nav_ENTER"] == nil, "browse resumed holding ENTER again")

-- A summoned HUD is the OTHER installer of these bindings, and the two
-- are why the key rides its own message: the `mpvtk-hud` opts blob would
-- have covered this case and not the browse one above it, since
-- `mpvtk-active` carries no opts at all.
fake.send("mpvtk-active", "no")
fake.send("mpvtk-hud", "yes", fake.token({ hide = 4, mode = "hover", grab = true }))
fake.key("mpvtk_wake")
ok(fake.log.keybinds["mpvtk_nav_j"] ~= nil,
   "a keyboard-summoned HUD bound ENTER instead of the select key")
ok(fake.log.keybinds["mpvtk_nav_ENTER"] == nil,
   "a keyboard-summoned HUD took ENTER back")

-- The gamepad's Confirm sends the CONFIGURED key (conf.select_key, the
-- Python half), so the renderer's own "is this Select?" test has to ask
-- the same question. Asking `arg == 'ENTER'` sent A over a hidden HUD to
-- mpv's own keypress path, where nothing is listening.
fake.send("mpvtk-hud", "no")
fake.send("mpvtk-hud", "yes", fake.token({ hide = 4, mode = "hover" }))
fake.send("mpvtk-gamepad", fake.token({
    { "GAMEPAD_ACTION_DOWN", "key", "j", 0 },
}))
fake.send("mpvtk-hud-skip", "Skip Intro")
fake.advance(1)
fake.reset_events()
fake.key("mpvtk_gp_GAMEPAD_ACTION_DOWN")
ok(last_event("hudskip") ~= nil,
   "gamepad Confirm on the remapped key did not mean Select")

-- Cleared falls back rather than unbinding, for the reason conf.select_key
-- gives: a UI with no select key is one only the mouse can operate, and
-- the settings screen that would fix it is inside it.
fake.send("mpvtk-hud", "no")
fake.send("mpvtk-active", "yes")
fake.send("mpvtk-select-key", "")
ok(fake.log.keybinds["mpvtk_nav_ENTER"] ~= nil,
   "a cleared select key left nothing bound")
ok(fake.log.keybinds["mpvtk_nav_j"] == nil, "the old select key was left bound")

-- ================================================ libass \fs stretch
--
-- libass reads `\fs` as the face's ascender+descender box rather than as
-- its em, and that box is font-relative -- 150 for DejaVu Sans, 172 for
-- Segoe UI, both measured. Feeding the size straight in drew every string
-- 13% smaller on Windows, with every box around it the same size, because
-- the width table carried the same per-face factor and predicted the
-- smaller text correctly. mpvtk/metrics.py sends the stretch; this is the
-- half that applies it.

--- The `\fs` in the ASS the renderer last published. The render is paced
--- by a timer, so it has to be let run before there is anything to read.
local function fs_in_ass()
    fake.advance(1)
    fake.fire_timers()
    return tonumber((fake.osd.data or ""):match("\\fs([%d%.]+)"))
end

scene({ { id = "t", t = "text", x = 10, y = 10, w = 200, h = 30,
          size = 20, c = "ffffff", text = "Hxg" } })
eq(fs_in_ass(), 20, "an unmeasured face was stretched anyway")

fake.send("mpvtk-metrics", fake.token(
    { font = "Segoe UI", fs = 1.146667, widths = {}, kern = {} }))
scene({ { id = "t", t = "text", x = 10, y = 10, w = 200, h = 30,
          size = 20, c = "ffffff", text = "Hxg" } })
ok(math.abs((fs_in_ass() or 0) - 22.93) < 0.01,
   "a taller face was not stretched to draw at the reference size",
   tostring(fs_in_ass()))

-- Nothing to stretch by is the size this drew before, not a crash and not
-- a zero: a machine with no Pillow gets no metrics message at all.
fake.send("mpvtk-metrics", fake.token(
    { font = "Segoe UI", widths = {}, kern = {} }))
scene({ { id = "t", t = "text", x = 10, y = 10, w = 200, h = 30,
          size = 20, c = "ffffff", text = "Hxg" } })
eq(fs_in_ass(), 20, "a metrics message with no stretch changed the size")

-- ================================================ #871 a stale pointer
-- A touchscreen's first tap: mpv moves the pointer and presses in the same
-- breath, so the press can be dispatched before the mouse-pos observer has
-- run. Every press reads the pointer from mpv itself, or it hit-tests where
-- the pointer WAS (the reporter's root cause). Each kind of press, with the
-- observed position on one node and mpv's on another.
local function moved_but_not_observed(nodes, press)
    scene(nodes)
    point(50, 40)                                   -- observed: the first
    fake.log.props["mouse-pos"] = { x = 250, y = 40, hover = true }
    fake.reset_events()
    press()
    fake.log.props["mouse-pos"] = nil
end

moved_but_not_observed({ tile("tile-a", 0, 0), tile("tile-b", 200, 0) },
    function() fake.key("mbtn_left"); fake.key_up("mbtn_left") end)
ok(last_event("click") ~= nil and last_event("click").id == "tile-b",
   "#871: a press hit-tested where the pointer was")

moved_but_not_observed({ tile("tile-a", 0, 0, { dbl = true }),
                         tile("tile-b", 200, 0, { dbl = true }) },
    function() fake.key("mbtn_left_dbl") end)
ok(last_event("dbl") ~= nil and last_event("dbl").id == "tile-b",
   "#871: a double click hit-tested where the pointer was")

moved_but_not_observed({ tile("tile-a", 0, 0, { ctx = true }),
                         tile("tile-b", 200, 0, { ctx = true }) },
    function() fake.key("mbtn_right"); fake.key_up("mbtn_right") end)
ok(last_event("context") ~= nil and last_event("context").id == "tile-b",
   "#871: a right click hit-tested where the pointer was")

-- ================================================ drag to scroll (#870)
--
-- touch_scroll: a press on something that does not drag, inside a
-- scroller, becomes a scroll once it moves past the slop, and is then no
-- click.
-- Driven through the real mbtn_left down/up pair and the mouse-pos
-- observer, which is what mpv's touch emulation feeds (input.c
-- mp_input_add_touch_point / update_touch_point).
do
    fake.log.props["mouse-pos"] = nil
    local function touch(mode)
        fake.send("mpvtk-wheel", fake.token({ touch = mode }))
    end
    local function swipe(x1, y1, x2, y2)
        fake.mouse(x1, y1)
        fake.key("mbtn_left")
        local steps = 5
        for i = 1, steps do
            fake.mouse(x1 + (x2 - x1) * i / steps, y1 + (y2 - y1) * i / steps)
        end
        fake.key_up("mbtn_left")
        -- Painted, so the next hit test sees the scrolled geometry.
        fake.advance(0.1); fake.fire_timers()
    end
    local function tap(x, y)
        fake.mouse(x, y); fake.key("mbtn_left"); fake.key_up("mbtn_left")
    end
    local function dstate()
        fake.send("mpvtk-debug", fake.token({ cmd = "state" }))
        return last_event("debug_state") or {}
    end
    local function frame() fake.advance(0.1); fake.fire_timers() end
    local function nothing_else(what)
        ok(last_event("click") == nil, what .. ": no click fired")
        ok(last_event("select") == nil, what .. ": no row was selected")
        local dragged = false
        for _, c in ipairs(fake.log.commands) do
            if c[1] == "begin-vo-dragging" then dragged = true end
        end
        ok(not dragged, what .. ": no window drag was started")
    end

    -- the library: a page, a carousel row in it, tiles in both
    local LIB = {
        { id = "page", t = "scroll", axis = "y", x = 0, y = 0, w = 1280,
          h = 720, cw = 1280, ch = 4000 },
        { id = "row", t = "scroll", axis = "x", sc = "page", x = 0, y = 300,
          w = 1280, h = 200, cw = 5000, ch = 200 },
        { id = "pt", t = "rect", sc = "page", x = 40, y = 100, w = 300,
          h = 120, click = true },
        { id = "rt", t = "rect", sc = "row", x = 40, y = 320, w = 140,
          h = 160, click = true },
    }
    touch("on")
    scene(LIB); frame()
    fake.reset_events(); fake.log.commands = {}
    swipe(100, 200, 100, 80)
    eq(offset("page"), 120, "touch on: a vertical swipe on a tile scrolls the page")
    nothing_else("page swipe")

    -- the page is 120 down, so the row is at y 180..380 on screen
    fake.reset_events()
    swipe(150, 280, 30, 280)
    eq(offset("row"), 120, "touch on: a sideways swipe in a carousel scrolls the row")
    eq(offset("page"), 120, "...and leaves the page where it was")
    nothing_else("row swipe")

    -- rt is now at x -80..60, y 200..360 on screen
    fake.reset_events()
    tap(30, 280)
    ok(last_event("click") and last_event("click").id == "rt",
       "touch on: a tap is still a click")

    fake.reset_events()
    swipe(30, 280, 34, 275)
    ok(last_event("click") and last_event("click").id == "rt",
       "touch on: a wobble inside the slop is still a click")

    -- off: a press is only ever a click
    touch("off")
    scene(LIB); frame()
    local before = offset("page")
    fake.reset_events()
    swipe(100, 200 - before, 100, 80 - before)
    eq(offset("page"), before, "touch off: a swipe scrolls nothing")

    -- a dropdown popup longer than its box
    touch("on")
    local items = {}
    for i = 1, 40 do items[i] = "Item " .. i end
    local DDL = { { id = "dd", t = "dropdown", x = 40, y = 40, w = 200,
                    h = 30, size = 18, items = items, sel = 0 } }
    scene(DDL); frame()
    tap(100, 55); frame()
    local g0 = dstate()
    eq(g0.dd_open, "dd", "the popup is open")
    fake.reset_events(); fake.log.commands = {}
    local top = g0.dd_scroll or 0
    swipe(100, 300, 100, 150)
    frame()
    local g1 = dstate()
    ok((g1.dd_scroll or 0) > top, "touch on: a swipe in a long popup scrolls it",
       string.format("dd_scroll %s -> %s", tostring(top), tostring(g1.dd_scroll)))
    eq(g1.dd_open, "dd", "...and leaves it open")
    nothing_else("popup swipe")
    fake.reset_events()
    tap(100, 200)
    ok(last_event("select") ~= nil, "touch on: a tap in the popup still picks a row")

    -- a modal with a scrolling body (Playback Info's shape)
    scene({ { id = "dlg", t = "layer", kind = "modal", mod = true,
              x = 340, y = 100, w = 600, h = 500 },
            vscroll("dlg-body", 400, 2000, { mod = true, x = 340, y = 150,
                                             w = 600 }) })
    frame()
    fake.reset_events(); fake.log.commands = {}
    swipe(600, 500, 600, 300)
    eq(offset("dlg-body"), 200, "touch on: a swipe scrolls a dialog's body")
    ok(last_event("dismiss") == nil, "...and does not dismiss the dialog")
    nothing_else("modal swipe")

    -- the summoned playback HUD: its dropdown popup and its scroller
    -- summoned as the HUD tests above do: engage, then two pointer events
    -- (the first only records the position)
    fake.send("mpvtk-hud", "no")
    fake.send("mpvtk-hud", "yes", fake.token({ hide = 4, mode = "hover" }))
    fake.observe("mouse-pos", { x = 640, y = 300, hover = true })
    fake.observe("mouse-pos", { x = 640, y = 360, hover = true })
    scene({ { id = "hud-bar", t = "rect", x = 0, y = 640, w = 1280, h = 80 },
            { id = "hud-sub", t = "dropdown", x = 900, y = 600, w = 300,
              h = 30, size = 18, items = items, sel = 0 } })
    frame()
    tap(1000, 615); frame()
    local h0 = dstate()
    eq(h0.dd_open, "hud-sub", "the HUD's popup is open")
    fake.reset_events(); fake.log.commands = {}
    local hg = h0.dd_scroll or 0
    swipe(1000, 550, 1000, 350)   -- the popup opens upward, above the bar
    frame()
    local h1 = dstate()
    ok((h1.dd_scroll or 0) ~= hg, "touch on: a swipe scrolls a HUD popup",
       string.format("dd_scroll %s -> %s", tostring(hg), tostring(h1.dd_scroll)))
    nothing_else("HUD popup swipe")
    tap(1000, 450)          -- pick a row, closing it
    scene({ { id = "hud-bar", t = "rect", x = 0, y = 640, w = 1280, h = 80 },
            { id = "dlg", t = "layer", kind = "modal", mod = true,
              x = 340, y = 100, w = 600, h = 500 },
            vscroll("hud-info-scroll", 400, 2000, { mod = true, x = 340,
                                                     y = 150, w = 600 }) })
    frame()
    fake.reset_events(); fake.log.commands = {}
    swipe(600, 500, 600, 350)
    eq(offset("hud-info-scroll"), 150,
       "touch on: a swipe scrolls the HUD's info panel")
    nothing_else("HUD panel swipe")

    -- MPV's mouse modality (click = false): a press on bare video starts a
    -- window drag. Bare space inside one of the HUD's own scrollers, with
    -- no dialog round it, must scroll instead -- not do both.
    fake.send("mpvtk-hud", "no")
    fake.send("mpvtk-hud", "yes", fake.token({ hide = 4, mode = "hover",
                                               click = false }))
    fake.observe("mouse-pos", { x = 640, y = 300, hover = true })
    fake.observe("mouse-pos", { x = 640, y = 360, hover = true })
    scene({ { id = "hud-bar", t = "rect", x = 0, y = 640, w = 1280, h = 80 },
            vscroll("hud-list", 400, 2000, { x = 340, y = 150, w = 600 }) })
    frame()
    fake.reset_events(); fake.log.commands = {}
    swipe(600, 500, 600, 350)
    eq(offset("hud-list"), 150, "touch on: bare space in a HUD scroller scrolls")
    nothing_else("HUD bare-space swipe")
    fake.send("mpvtk-hud", "no")
    touch("off")
    scene({}); frame()
end

-- ============================================ a menu longer than the window
--
-- Parity with the dropdown popup (Izzie, 2026-11-22): a gear submenu like
-- Secondary Subtitle lists every track, and before this the rows past the
-- window's edge were drawn off screen and unreachable by any input.
do
    fake.log.props["mouse-pos"] = nil
    fake.send("mpvtk-active", "yes")   -- the HUD cases above left playback
    local items = {}
    for i = 1, 60 do items[i] = "Track " .. i end
    local LONG = { id = "mnu", t = "menu", x = 900, y = 20, w = 300, rh = 30,
                   size = 18, items = items }
    local function frame() fake.advance(0.1); fake.fire_timers() end
    local function dstate()
        fake.send("mpvtk-debug", fake.token({ cmd = "state" }))
        return last_event("debug_state") or {}
    end
    local function wheel(dir, steps)
        fake.send("mpvtk-debug", fake.token({ cmd = "wheel", dir = dir,
                                              axis = "y", steps = steps }))
    end

    scene({ LONG }); frame()
    fake.mouse(1000, 100)
    wheel(1, 2); frame()
    eq(dstate().menu_scroll, 6, "the wheel scrolls a menu longer than the window")

    -- the row under the pointer is the scrolled one, not the drawn index
    fake.reset_events()
    fake.mouse(1000, 20 + 15)       -- the first visible row
    fake.key("mbtn_left"); fake.key_up("mbtn_left")
    local sel = last_event("select")
    eq(sel and sel.index, 6, "clicking the top visible row picks the scrolled item")

    -- the last item can be reached at all
    scene({ LONG }); frame()
    fake.reset_events()
    fake.send("mpvtk-debug", fake.token({ cmd = "menu", index = 59 }))
    sel = last_event("select")
    eq(sel and sel.index, 59, "the last of 60 rows can be picked")

    -- keyboard: walking down keeps the cursor inside the drawn window
    scene({}); frame()
    scene({ LONG }); frame()
    eq(dstate().menu_scroll, 0, "a menu opens at its top")
    for _ = 1, 40 do fake.send("mpvtk-debug", fake.token({ cmd = "nav", dir = "down" })) end
    frame()
    local s = dstate()
    ok((s.menu_scroll or 0) > 0 and s.nav_pidx and s.nav_pidx >= s.menu_scroll,
       "DOWN past the window scrolls the menu with it",
       string.format("pidx %s scroll %s", tostring(s.nav_pidx), tostring(s.menu_scroll)))

    -- a menu that fits is untouched: no scroll, the wheel is not its
    scene({ { id = "short", t = "menu", x = 40, y = 40, w = 200, rh = 30,
              size = 18, items = { "Screenshot", "Playback Data" } } })
    frame()
    fake.mouse(100, 60)
    wheel(1, 2); frame()
    eq(dstate().menu_scroll or 0, 0, "a menu that fits does not scroll")

    -- touch: a drag scrolls it and picks nothing
    fake.send("mpvtk-wheel", fake.token({ touch = "on" }))
    scene({ LONG }); frame()
    fake.reset_events()
    fake.mouse(1000, 500); fake.key("mbtn_left")
    for i = 1, 5 do fake.mouse(1000, 500 - 40 * i) end
    fake.key_up("mbtn_left"); frame()
    ok((dstate().menu_scroll or 0) > 0, "touch on: a drag scrolls a long menu")
    ok(last_event("select") == nil and last_event("dismiss") == nil,
       "touch on: ...and neither picks nor closes it")
    fake.send("mpvtk-wheel", fake.token({ touch = "off" }))
    scene({}); frame()
end


-- ================================================ how a held gesture ends
--
-- `state.gestures` is the one list of them. Each row here presses, moves far
-- enough to be that gesture, and reads what the next move would change, so a
-- gesture missing from the list fails by name.
do
    fake.send("mpvtk-hud", "no"); fake.send("mpvtk-active", "yes")
    fake.log.props["mouse-pos"] = nil
    fake.log.props["osd-width"], fake.log.props["osd-height"] = 1280, 720
    fake.send("mpvtk-wheel", fake.token({ touch = "on" }))
    local function frame() fake.advance(0.1); fake.fire_timers() end
    local function dstate()
        fake.send("mpvtk-debug", fake.token({ cmd = "state" }))
        return last_event("debug_state") or {}
    end
    -- The real pair: mpv sends the up of a bound button wherever it lands.
    local function down(x, y) fake.mouse(x, y); fake.key("mbtn_left") end
    local function up() fake.key_up("mbtn_left") end
    local items = {}
    for i = 1, 60 do items[i] = "Row " .. i end
    local MENU = { id = "mnu", t = "menu", x = 900, y = 20, w = 300, rh = 30,
                   size = 18, items = items }
    local PAGE = { id = "gpage", t = "scroll", axis = "y", x = 0, y = 0,
                   w = 1280, h = 720, cw = 1280, ch = 8000, bar = true }
    local TILE = { id = "gtile", t = "rect", sc = "gpage", x = 40, y = 100,
                   w = 300, h = 3000, click = true, dbl = true }
    local function events(t)
        local c = 0
        for _, e in ipairs(fake.log.events) do
            if type(e) == "table" and e.t == t then c = c + 1 end
        end
        return c
    end

    local GESTURES = {
        { name = "a drag on a tile", scrolls = true, nodes = { PAGE, TILE },
          from = { 100, 600 }, to = { 100, 500 }, off = { 100, -40 },
          read = function() return offset("gpage") end },
        { name = "the page's scrollbar", scrolls = true,
          nodes = { PAGE, TILE },
          bar = 35, from = { 1276, 10 }, to = { 1276, 100 }, off = { 1300, 200 },
          read = function() return offset("gpage") end },
        { name = "a menu's scrollbar", scrolls = true, menu = true,
          nodes = { MENU },
          bar = 35, from = { 1196, 40 }, to = { 1196, 150 }, off = { 1300, 300 },
          read = function() return dstate().menu_scroll or 0 end },
        { name = "a drag on a menu", scrolls = true, menu = true,
          nodes = { MENU },
          from = { 1000, 500 }, to = { 1000, 400 }, off = { 1000, -40 },
          read = function() return dstate().menu_scroll or 0 end },
        { name = "a slider",
          nodes = { { id = "gsl", t = "slider", x = 100, y = 300, w = 1000,
                      h = 30, min = 0, max = 1000, value = 0 } },
          from = { 150, 315 }, to = { 400, 315 }, off = { 600, -40 },
          read = function() return (last_event("change") or {}).value end },
        { name = "a text selection",
          nodes = { { id = "gtb", t = "textbox", x = 100, y = 300, w = 600,
                      h = 30, size = 18, text = string.rep("word ", 12) } },
          from = { 110, 315 }, to = { 200, 315 }, off = { 400, -40 },
          read = function()
              return ((dstate().tb or {}).gtb or {}).cursor end },
        { name = "a window resize",
          nodes = { { id = "ggrip", t = "rect", x = 1258, y = 698, w = 22,
                      h = 22, wsize = "se" } },
          from = { 1270, 710 }, to = { 1300, 730 }, off = { 1350, 780 },
          read = function() return fake.log.props["geometry"] end },
        { name = "a comic page",
          nodes = {}, pan = true,
          from = { 600, 400 }, to = { 600, 350 }, off = { 600, -40 },
          read = function() return fake.log.props["video-pan-y"] end },
    }
    local function pan(on)
        fake.send("mpvtk-vpan", fake.token(on and {
            on = true, unitx = 1280, unity = 2000, step = 60,
            minx = 0, maxx = 0, miny = -0.4, maxy = 0.4 } or { on = false }))
    end
    local round = 0
    local function begin(g)
        round = round + 1
        fake.key_up("mbtn_left")
        pan(false); scene({}); frame()
        fake.mouse(2, 2)
        fake.log.props["video-pan-y"] = 0
        fake.log.props["geometry"] = nil
        pan(g.pan)
        -- A menu keeps its offset while its rows stay the same.
        scene(g.nodes); frame(); fake.reset_events()
        down(g.from[1], g.from[2])
        fake.advance(1)
        fake.mouse(g.to[1], g.to[2]); frame()
    end
    local function move(g, dx, dy)
        fake.advance(1)
        fake.mouse(g.to[1] + dx, g.to[2] + dy); frame()
    end

    for _, g in ipairs(GESTURES) do
        -- the control for everything below: it moves what it says it moves
        begin(g)
        local a = g.read(); move(g, -30, -30)
        ok(g.read() ~= a, g.name .. ": moving moves it", tostring(a))

        begin(g)
        a = g.read()
        fake.advance(1)
        fake.observe("mouse-pos", { x = g.off[1], y = g.off[2],
                                    hover = false }); frame()
        local b = g.read()
        ok(b ~= a, g.name .. ": it goes on past the window's edge",
           tostring(a))
        move(g, 0, 0); move(g, 7, 33)
        ok(g.read() ~= b, g.name .. ": ...and once the pointer is back")
        up()

        begin(g)
        fake.send("mpvtk-active", "no"); frame()
        fake.send("mpvtk-active", "yes")
        pan(g.pan); scene(g.nodes); frame(); fake.reset_events()
        a = g.read()
        for i = 1, 3 do move(g, 11 * i, 23 * i) end
        eq(g.read(), a, g.name .. ": playback taking the window ends it")
        fake.reset_events(); up()
        for _, e in ipairs({ "click", "select", "change", "commit" }) do
            eq(events(e), 0, g.name .. ": ...and its release does no " .. e)
        end

        -- A dialog opening. What scrolls stops; a value, a selection or a
        -- size being dragged is not thrown away.
        begin(g)
        local with = { unpack(g.nodes) }
        with[#with + 1] = { id = "gdlg", t = "layer", kind = "modal",
                            mod = true, x = 400, y = 200, w = 300, h = 200 }
        scene(with); frame()
        a = g.read()
        for i = 1, 3 do move(g, 11 * i, 23 * i) end
        if g.scrolls then
            eq(g.read(), a, g.name .. ": a dialog opening stops it")
            fake.reset_events(); up()
            eq(events("click") + events("select"), 0,
               g.name .. ": ...and the release picks nothing")
        elseif not g.pan then
            ok(g.read() ~= a, g.name .. ": a dialog opening leaves it alone",
               tostring(a))
            up()
        end
        scene({}); frame()

        -- Its own scenes, which a drag makes many of, do not end it.
        begin(g)
        a = g.read()
        for i = 1, 5 do
            local s = (g.bar and 1 or -1) * i
            scene(g.nodes); frame(); move(g, 20 * s, (g.bar or 35) * s)
            local now = g.read()
            ok(now ~= a, g.name .. ": scene " .. i .. " leaves it going")
            a = now
        end
        up()
    end

    pan(false)

    -- A menu's rows changing under a held press: the row it was pressed on
    -- is not the row that is there now.
    local other = {}
    for i = 1, 60 do other[i] = "Other " .. i end
    local function list_top(kind)
        fake.send("mpvtk-debug", fake.token({ cmd = "state" }))
        local s = last_event("debug_state") or {}
        return ((kind == "menu" and s.menu_geo or s.dd_geo) or {}).off
    end
    for _, how in ipairs({ "still", "dragged" }) do
        for _, kind in ipairs({ "menu", "dropdown" }) do
            local function nodes(rows)
                if kind == "menu" then
                    return { { id = "mnu", t = "menu", x = 900, y = 20,
                               w = 300, rh = 30, size = 18, items = rows } }
                end
                return { { id = "gdd", t = "dropdown", x = 900, y = 20,
                           w = 300, h = 30, size = 18, items = rows,
                           sel = 0 } }
            end
            scene({}); frame()
            scene(nodes(items)); frame()
            if kind == "dropdown" then
                down(1000, 35); up(); frame()
            end
            fake.reset_events()
            down(1000, 300)
            if how == "dragged" then fake.mouse(1000, 250); frame() end
            -- Released before the new rows are even painted.
            scene(nodes(other))
            local at = list_top(kind)
            if how == "dragged" then
                fake.mouse(1000, 130)
                eq(list_top(kind), at, "a " .. kind
                   .. "'s rows changed under a drag: it stops")
            end
            up()
            eq(events("select"), 0, string.format(
                "a %s's rows changed under a %s press: nothing is picked",
                kind, how))
            frame()
            eq(list_top(kind), kind == "menu" and 0 or at,
               "...and nothing moves after it (a new menu is at its top)")
            down(1000, 300); up()
            eq(events("select"), 1,
               "..." .. kind .. ": and the next press picks as usual")
        end
    end

    -- ...which is about the drags on that menu, not on the page.
    scene({}); frame(); scene({ PAGE, TILE }); frame()
    down(100, 600); fake.mouse(100, 560); frame()
    scene({ PAGE, TILE, MENU }); frame()
    fake.mouse(100, 500); frame()
    eq(offset("gpage"), 100, "a menu opening leaves a drag on the page going")
    up()

    -- A drag that began IN a dialog is not ended by that dialog.
    local DLG = { { id = "gdlg", t = "layer", kind = "modal", mod = true,
                    x = 340, y = 100, w = 600, h = 500 },
                  vscroll("gbody", 400, 4000, { mod = true, x = 340, y = 150,
                                                w = 600 }) }
    scene(DLG); frame()
    down(600, 500)
    for i = 1, 4 do
        fake.mouse(600, 500 - 40 * i); scene(DLG); frame()
        eq(offset("gbody"), 40 * i, "a drag in a dialog survives its scene " .. i)
    end
    up(); scene({}); frame()

    -- The HUD's auto-hide, over every gesture it can hold: the release is
    -- what lets it go.
    for _, g in ipairs({
        { name = "a drag on a HUD list", from = { 600, 500 },
          to = { 600, 400 } },
        { name = "a HUD list's scrollbar", from = { 936, 160 },
          to = { 936, 200 } },
    }) do
        fake.send("mpvtk-hud", "no")
        fake.send("mpvtk-hud", "yes", fake.token({ hide = 4,
                                                   mode = "hover" }))
        fake.observe("mouse-pos", { x = 640, y = 300, hover = true })
        fake.observe("mouse-pos", { x = 640, y = 360, hover = true })
        scene({ { id = "hud-bar", t = "rect", x = 0, y = 640, w = 1280,
                  h = 80 },
                vscroll("hud-list", 400, 4000, { x = 340, y = 150, w = 600,
                                                 bar = true }) })
        frame()
        down(g.from[1], g.from[2]); fake.mouse(g.to[1], g.to[2]); frame()
        ok(offset("hud-list") > 0, g.name .. " scrolls it")
        fake.reset_events()
        for _ = 1, 3 do fake.advance(4.1); fake.fire_timers() end
        ok((last_event("hud") or {}).active ~= false,
           g.name .. ": the controls stay up past three delays")
        up()
        fake.advance(4.1); fake.fire_timers()
        ok((last_event("hud") or {}).active == false,
           g.name .. ": ...and go one delay after the release")
    end
    fake.send("mpvtk-hud", "no"); fake.send("mpvtk-active", "yes")

    -- I27. The second press of a double click has already run when mpv
    -- sends mbtn_left_dbl (measured: down, up, down, dbl, up), so "that
    -- press scrolled" is asked about the press before it.
    local function swipe_then_press()
        down(100, 600)
        for i = 1, 4 do fake.mouse(100, 600 - 25 * i) end
        up(); frame()
        fake.reset_events()
        fake.key("mbtn_left"); fake.key("mbtn_left_dbl"); up()
    end
    scene({ PAGE, TILE }); frame()
    swipe_then_press()
    eq(events("dbl"), 0, "a press right after a drag is not a double click")
    eq(events("click"), 1, "...it is a click")
    fake.reset_events()
    down(100, 300); up()
    fake.key("mbtn_left"); fake.key("mbtn_left_dbl"); up()
    eq(events("dbl"), 1, "two plain clicks are still a double click")
    swipe_then_press()
    fake.reset_events()
    fake.key("mbtn_left"); fake.key("mbtn_left_dbl"); up()
    eq(events("dbl"), 1, "...also once the drag is two presses back")

    -- I31. Nothing else moves the highlight after a drag: the pointer has
    -- stopped.
    local tiles = { PAGE }
    for i = 0, 9 do
        tiles[#tiles + 1] = { id = "ht" .. i, t = "rect", sc = "gpage",
                              x = 40, y = 200 * i, w = 300, h = 200,
                              click = true }
    end
    scene({}); frame(); scene(tiles); frame()
    fake.mouse(100, 500); frame()
    eq(dstate().hover, "ht2", "the tile under the pointer is lit")
    fake.key("mbtn_left")
    fake.mouse(100, 450); frame()
    fake.mouse(500, 250); frame()
    up()
    eq(dstate().hover, nil, "released beside the tiles: none is lit")
    scene({}); frame(); scene(tiles); frame()
    fake.mouse(100, 500); frame()
    fake.key("mbtn_left")
    fake.mouse(100, 450); frame()
    fake.mouse(500, 400); frame()
    fake.mouse(100, 150)       -- 350 up, so 150 is 500 down the page...
    up()                       -- ...which has not been painted yet
    eq(dstate().hover, "ht2",
       "released before the paint: the tile the paint will show there")
    fake.send("mpvtk-wheel", fake.token({ touch = "off" }))
    scene({}); frame()
end


-- ============================== a long list moves from where it is DRAWN
--
-- Opening a list on its last row stores that row as the offset and draws
-- the last windowful. Everything that then moves it has to start from what
-- is on screen.
do
    fake.send("mpvtk-hud", "no"); fake.send("mpvtk-active", "yes")
    fake.log.props["mouse-pos"] = nil
    fake.send("mpvtk-wheel", fake.token({ touch = "on" }))
    local items = {}
    for i = 1, 60 do items[i] = "Row " .. i end
    local function frame() fake.advance(0.1); fake.fire_timers() end
    local function dstate()
        fake.send("mpvtk-debug", fake.token({ cmd = "state" }))
        return last_event("debug_state") or {}
    end
    -- Open each kind of list; `sel` only means something to a dropdown.
    local KINDS = {
        dropdown = function(sel)
            scene({}); frame()
            scene({ { id = "ldd", t = "dropdown", x = 900, y = 20, w = 300,
                      h = 30, size = 18, items = items, sel = sel or 0 } })
            frame()
            fake.mouse(1000, 35); fake.key("mbtn_left")
            fake.key_up("mbtn_left"); frame()
            return dstate().dd_geo
        end,
        menu = function()
            scene({}); frame()
            scene({ { id = "lmnu", t = "menu", x = 900, y = 20, w = 300,
                      rh = 30, size = 18, items = items } })
            frame()
            return dstate().menu_geo
        end,
    }
    local function top(kind)
        local s = dstate()
        return ((kind == "menu" and s.menu_geo or s.dd_geo) or {}).off
    end

    local g = KINDS.dropdown(59)
    local last = 60 - g.n
    eq(g.off, last, "opened on its last row, the last windowful is drawn")
    fake.mouse(1000, g.y + g.ih * 5)
    fake.key("wheel_up", { scale = 1 }); frame()
    eq(top("dropdown"), last - 3, "one notch up moves it")
    -- Notches arrive faster than paints.
    for _ = 1, 3 do fake.key("wheel_up", { scale = 1 }) end
    frame()
    eq(top("dropdown"), last - 12, "three notches in one frame all count")

    g = KINDS.dropdown(59)
    local y = g.y + g.ih * 3.5
    fake.mouse(1000, y); fake.key("mbtn_left")
    for i = 1, 4 do
        fake.mouse(1000, y + g.ih * i); frame()
        eq(top("dropdown"), last - i, "a drag of " .. i .. " rows moves it " .. i)
    end
    fake.key_up("mbtn_left")

    for _, kind in ipairs({ "dropdown", "menu" }) do
        g = KINDS[kind](0)
        -- the track, well below the thumb
        local ty = g.y + g.n * g.ih * 0.7
        fake.mouse(g.x + g.w - 5, ty); fake.key("mbtn_left"); frame()
        local there = top(kind)
        ok(there > 0, kind .. ": a click on the track jumps to it")
        for i = 1, 4 do
            fake.mouse(g.x + g.w - 5, ty + i * 0.5); frame()
            ok(math.abs(top(kind) - there) <= 1,
               kind .. ": ...and the thumb stays under the pointer",
               there .. " -> " .. tostring(top(kind)))
        end
        fake.key_up("mbtn_left")

        -- Page keys: ENTER acts on the cursor, so it has to be on screen.
        g = KINDS[kind](0)
        for i = 1, 8 do
            navkey("PGDWN"); frame()
            local at, off = dstate().nav_pidx, top(kind)
            ok(at ~= nil and at >= off and at < off + g.n, string.format(
                "%s: Page Down %d leaves the cursor on a drawn row", kind, i),
               tostring(at) .. " with " .. off .. " on top")
        end
        ok(top(kind) > 0, kind .. ": ...and scrolls once it has to")
        local at = dstate().nav_pidx or -1
        navkey("PGUP"); frame()
        ok((dstate().nav_pidx or -1) < at, kind .. ": Page Up goes back up")
        at = dstate().nav_pidx
        fake.reset_events(); navkey("ENTER")
        eq((last_event("select") or {}).index, at,
           kind .. ": and ENTER picks that row")

        -- The wheel and then a key: from the rows that are on screen, not
        -- from a cursor that was left behind.
        for _, case in ipairs({
            -- notches down from the top, key, the row it goes to, the top
            { "DOWN", 0, 0 }, { "PGDWN", 3, 0 },
            { "UP", g.n - 1, 0 }, { "PGUP", g.n - 4, 0 },
        }) do
            -- A press anywhere ends the last case's cursor.
            scene({}); frame(); fake.mouse(10, 700)
            fake.key("mbtn_left"); fake.key_up("mbtn_left")
            g = KINDS[kind](0)
            fake.mouse(1000, g.y + g.ih * 5.5)
            for _ = 1, 10 do fake.key("wheel_down", { scale = 1 }) end
            frame()
            eq(top(kind), 30, kind .. ": the premise, wheeled away")
            for step = 1, 3 do
                navkey(case[1]); frame()
                local s, off = dstate(), top(kind)
                if step == 1 then
                    eq(s.nav_pidx, 30 + case[2], kind .. ": then "
                       .. case[1] .. " starts from a row that is there")
                    eq(off, 30, kind .. ": ...and the list stays put")
                end
                ok(s.nav_pidx >= off and s.nav_pidx < off + g.n,
                   kind .. ": " .. case[1] .. " " .. step .. " is drawn")
            end
        end
    end
    -- Input outruns the paint: a click is on the row on screen, however many
    -- notches came before it, and those still count.
    for _, touch in ipairs({ "off", "on" }) do
        fake.send("mpvtk-wheel", fake.token({ touch = touch }))
        for _, kind in ipairs({ "dropdown", "menu" }) do
            for notches = 1, 3 do
                g = KINDS[kind](0)
                fake.mouse(1000, g.y + g.ih * 5.5)
                fake.key("wheel_down", { scale = 1 }); frame()
                for _ = 1, notches do
                    fake.key("wheel_down", { scale = 1 })
                end
                fake.reset_events()
                fake.key("mbtn_left"); fake.key_up("mbtn_left")
                eq((last_event("select") or {}).index, 3 + 5, string.format(
                    "%s, touch %s: a click after %d unpainted notches",
                    kind, touch, notches))
                g = KINDS[kind](0)
                for _ = 1, notches do
                    fake.key("wheel_down", { scale = 1 })
                end
                frame()
                eq(top(kind), 3 * notches, "...and every notch counts")
            end
        end
    end
    fake.send("mpvtk-wheel", fake.token({ touch = "off" }))
    scene({}); frame()
end


-- ========================================================== teardown

scene({})
eq(fake.scroll_prop()["logs"], nil, "state for a vanished node is dropped")

print(string.format("1..%d", n))
if failed > 0 then
    io.stderr:write(string.format("%d of %d failed\n", failed, n))
    os.exit(1)
end
os.exit(0)
