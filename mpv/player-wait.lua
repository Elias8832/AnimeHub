-- Anime Hub: a turning ring in the middle while the picture stands still
-- without being paused (Decision 162): the loaded part ran out, a jump waits
-- for its spot, or the disk is slow. Without it a stall looks like a still
-- picture. Loaded with the hub's controls and with plain mpv, files and streams.
-- Each look has its own: Float a thin bare arc that stretches and shrinks with
-- a glow, Dock the ring on a small disc of its dark glass. Plain mpv: the ring.
local o = { look = "" }
require("mp.options").read_options(o, "animehub_wait")
local RES_Y = 720
local KNOWN, SILENT = 0.4, 1.0 -- seconds of standing still: mpv says why / mpv says nothing
local FADE, FRAME = 0.2, 1 / 60

local ring = mp.create_osd_overlay("ass-events")
ring.z = -5 -- over the looks' shade, under their controls
local accent = "6FA4F2" -- the app's amber (#f2a46f), until the hub names the show's colour
local pos, sound, since = nil, nil, mp.get_time()
local waiting, show, last, ticker = false, 0, 0, nil

-- Whether the picture should be moving and isn't.
local function stalled(now)
    local p, s = mp.get_property_number("time-pos"), mp.get_property_number("audio-pts")
    local jump = mp.get_property_bool("seeking")
    local cache = jump or mp.get_property_bool("paused-for-cache")
    -- A held arrow key moves the spot with every jump: that isn't waiting yet.
    if p ~= pos or s ~= sound then
        pos, sound = p, s
        if not (waiting and cache) then since = now end
    end
    if mp.get_property_bool("idle-active") or mp.get_property_bool("eof-reached")
        or mp.get_property_bool("pause") and not jump then
        since = now
        return false
    end
    -- mpv says nothing about a slow disk, or with cache-pause=no. One picture
    -- held for long isn't a stall: what comes after it is loaded then.
    local empty = cache or mp.get_property_number("demuxer-cache-duration", 0) < 0.5
    return empty and now - since >= (cache and KNOWN or SILENT)
end

-- A band of a circle with round ends, from one angle on (degrees).
local function arc(cx, cy, r, width, from, sweep)
    local p = {}
    local function along(x, y, radius, a, b, steps)
        for i = 0, steps do
            local t = math.rad(a + (b - a) * i / steps)
            p[#p + 1] = string.format("%.2f %.2f", x + radius * math.cos(t), y + radius * math.sin(t))
        end
    end
    local to = from + sweep
    local a, b = math.rad(from), math.rad(to)
    along(cx, cy, r + width / 2, from, to, math.ceil(sweep / 4))
    if sweep < 360 then along(cx + r * math.cos(b), cy + r * math.sin(b), width / 2, to, to + 180, 8) end
    along(cx, cy, r - width / 2, to, from, math.ceil(sweep / 4))
    if sweep < 360 then along(cx + r * math.cos(a), cy + r * math.sin(a), width / 2, from + 180, from + 360, 8) end
    return "m " .. p[1] .. " l " .. table.concat(p, " ", 2)
end

local function part(path, color, a, extra)
    return string.format("{\\an7\\pos(0,0)\\bord0\\shad0%s\\1c&H%s&\\1a&H%02X&\\p1}%s{\\p0}",
        extra or "", color, math.floor(255 - (255 - a) * show + 0.5), path)
end

local looks = {}

-- Float: nothing but light. The arc is long, then short, while it turns.
function looks.soft(cx, cy, now)
    local sweep = 170 - 75 * math.cos(now * 1.5 * math.pi) -- both ends keep going forward
    local band = arc(cx, cy, 25 + 3 * (1 - show), 3.5, now * 300 % 360 - sweep / 2, sweep)
    return {
        part(band, "000000", 0x48, "\\blur5"), -- so it shows on a white scene too
        part(band, accent, 0x70, "\\blur9"),
        part(band, accent, 0),
    }
end

-- Dock: its glass with the thin light edge, and the ring inside.
function looks.deck(cx, cy, now)
    local size = 0.86 + 0.14 * show
    local r = 29 * size
    local disc = arc(cx, cy, r / 2, r, 0, 360)
    return {
        part(disc, "000000", 0x80, "\\blur12"),
        part(disc, "120F0E", 0x48),
        part(arc(cx, cy, r - 0.5, 1, 0, 360), "FFFFFF", 0xDC),
        part(arc(cx, cy, 14.5 * size, 3.5, 0, 360), "FFFFFF", 0xDB),
        part(arc(cx, cy, 14.5 * size, 3.5, now * 450 % 360, 100), accent, 0),
    }
end

local function plain(cx, cy, now)
    local whole = arc(cx, cy, 22, 4.5, 0, 360)
    return {
        part(whole, "000000", 0x50, "\\blur6"),
        part(whole, "FFFFFF", 0xB8),
        part(arc(cx, cy, 22, 4.5, now * 450 % 360, 100), accent, 0),
    }
end

local function draw(now)
    local d = mp.get_property_native("osd-dimensions") or {}
    local w = (d.w and d.h and d.h > 0) and RES_Y * d.w / d.h or 1280
    ring.res_x, ring.res_y = math.floor(w), RES_Y
    ring.data = table.concat((looks[o.look] or plain)(w / 2, RES_Y / 2, now), "\n")
    ring:update()
end

local function tick()
    local now = mp.get_time()
    local step = math.min(0.1, now - last) / FADE
    last = now
    show = math.max(0, math.min(1, show + (waiting and step or -step)))
    if show > 0 or waiting then return draw(now) end
    ring:remove()
    ticker:kill()
    ticker = nil
end

mp.add_periodic_timer(0.1, function()
    local now = mp.get_time()
    local was = waiting
    waiting = stalled(now)
    if waiting ~= was then mp.set_property_bool("user-data/anime-hub/waiting", waiting) end
    if waiting and not ticker then
        last = now
        ticker = mp.add_periodic_timer(FRAME, tick)
    end
end)

mp.register_script_message("anime-hub-info", function(raw)
    local data = require("mp.utils").parse_json(raw or "")
    local r, g, b = (type(data) == "table" and type(data.accent) == "string" and data.accent or ""):match("^#(%x%x)(%x%x)(%x%x)$")
    if r then accent = b .. g .. r end
end)
