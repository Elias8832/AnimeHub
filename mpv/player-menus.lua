-- Anime Hub: the menus of both player looks (player-soft.lua, player-deck.lua;
-- Decision 139). One card per button and one for the right click, drawn like the
-- app's right-click card and dropdowns (style.css #cm and #ddm: the same sizes,
-- colours, curves and icons, one CSS px = one unit of the 720-high space).
-- Loaded with dofile() by a look, which hands over a few functions (`host`).
local utils = require "mp.utils"
local unpack = table.unpack or unpack

local PAD, RADIUS, GAP = 5, 14, 1            -- #cm padding, border-radius, .cml gap
local WIDTH, LIST_W = 272, 390
local STILL_W, STILL_H = 80, 45              -- .cmha.still
local SURFACE = "211C1C"                     -- rgba(28,28,33), as BGR
local SOLID, GLASS = 0.955, 0.88             -- how much of it: alone, and over the blur
local INK, ROW, WHITE, MUTE, BLACK = "F1F3F3", "E9ECEC", "FFFFFF", "928C8C", "000000"
local FRAME = 0.008                          -- no more than 120 redraws a second
local STILL_ID, STILL_IDS = 44, 16           -- overlay-add slots (player-thumb has 43)
local LEVELS = 6                             -- fade steps baked into each still
local FONT = { [500] = "Anime Hub Medium", [600] = "Anime Hub SemiBold" }
local LINE = 1.303                           -- \fs counts the whole line, CSS px only the em

-- Heroicons 16 "micro" (MIT, web/icons/LICENSE-heroicons.txt) as the app shows
-- them (app.js ICON16), plus audio and full on the same 16-unit grid.
local ICON = {
    play = "m 3 3.73 b 3 3.18 3.3 2.68 3.78 2.42 b 4.26 2.15 4.84 2.17 5.3 2.47 l 12.01 6.73 b 12.44 7.01 12.71 7.49 12.71 8 b 12.71 8.51 12.44 8.99 12.01 9.27 l 5.3 13.53 b 4.84 13.83 4.26 13.85 3.78 13.58 b 3.3 13.32 3 12.81 3 12.27 l 3 3.73",
    pause = "m 4.5 2 l 5.5 2 b 5.78 2 6 2.22 6 2.5 l 6 13.5 b 6 13.78 5.78 14 5.5 14 l 4.5 14 b 4.22 14 4 13.78 4 13.5 l 4 2.5 b 4 2.22 4.22 2 4.5 2 m 10.5 2 l 11.5 2 b 11.78 2 12 2.22 12 2.5 l 12 13.5 b 12 13.78 11.78 14 11.5 14 l 10.5 14 b 10.22 14 10 13.78 10 13.5 l 10 2.5 b 10 2.22 10.22 2 10.5 2",
    subs = "m 3.5 3 l 12.5 3 b 13.88 3 15 4.12 15 5.5 l 15 10.5 b 15 11.88 13.88 13 12.5 13 l 3.5 13 b 2.12 13 1 11.88 1 10.5 l 1 5.5 b 1 4.12 2.12 3 3.5 3 m 4.25 6 b 3.84 6 3.5 6.34 3.5 6.75 b 3.5 7.16 3.84 7.5 4.25 7.5 l 11.75 7.5 b 12.16 7.5 12.5 7.16 12.5 6.75 b 12.5 6.34 12.16 6 11.75 6 l 4.25 6 m 4.25 8.75 b 3.84 8.75 3.5 9.09 3.5 9.5 b 3.5 9.91 3.84 10.25 4.25 10.25 l 6.25 10.25 b 6.66 10.25 7 9.91 7 9.5 b 7 9.09 6.66 8.75 6.25 8.75 l 4.25 8.75 m 9 8.75 b 8.59 8.75 8.25 9.09 8.25 9.5 b 8.25 9.91 8.59 10.25 9 10.25 l 11.75 10.25 b 12.16 10.25 12.5 9.91 12.5 9.5 b 12.5 9.09 12.16 8.75 11.75 8.75 l 9 8.75",
    picture = "m 3.25 2.5 l 12.75 2.5 b 13.99 2.5 15 3.51 15 4.75 l 15 9.75 b 15 10.99 13.99 12 12.75 12 l 3.25 12 b 2.01 12 1 10.99 1 9.75 l 1 4.75 b 1 3.51 2.01 2.5 3.25 2.5 m 3.25 4 b 2.84 4 2.5 4.34 2.5 4.75 l 2.5 9.75 b 2.5 10.16 2.84 10.5 3.25 10.5 l 12.75 10.5 b 13.16 10.5 13.5 10.16 13.5 9.75 l 13.5 4.75 b 13.5 4.34 13.16 4 12.75 4 l 3.25 4 m 5.75 13 l 10.25 13 b 10.66 13 11 13.34 11 13.75 l 11 13.75 b 11 14.16 10.66 14.5 10.25 14.5 l 5.75 14.5 b 5.34 14.5 5 14.16 5 13.75 l 5 13.75 b 5 13.34 5.34 13 5.75 13",
    list = "m 2.75 3 l 13.25 3 b 13.66 3 14 3.34 14 3.75 l 14 3.75 b 14 4.16 13.66 4.5 13.25 4.5 l 2.75 4.5 b 2.34 4.5 2 4.16 2 3.75 l 2 3.75 b 2 3.34 2.34 3 2.75 3 m 2.75 7.25 l 13.25 7.25 b 13.66 7.25 14 7.59 14 8 l 14 8 b 14 8.41 13.66 8.75 13.25 8.75 l 2.75 8.75 b 2.34 8.75 2 8.41 2 8 l 2 8 b 2 7.59 2.34 7.25 2.75 7.25 m 2.75 11.5 l 7.75 11.5 b 8.16 11.5 8.5 11.84 8.5 12.25 l 8.5 12.25 b 8.5 12.66 8.16 13 7.75 13 l 2.75 13 b 2.34 13 2 12.66 2 12.25 l 2 12.25 b 2 11.84 2.34 11.5 2.75 11.5",
    next = "m 3 3.9 b 3 3.53 3.2 3.2 3.53 3.02 b 3.85 2.85 4.24 2.87 4.55 3.07 l 10.75 7.17 b 11.03 7.36 11.19 7.67 11.19 8 b 11.19 8.33 11.03 8.64 10.75 8.83 l 4.55 12.93 b 4.24 13.13 3.85 13.15 3.53 12.98 b 3.2 12.8 3 12.47 3 12.1 l 3 3.9 m 12.75 3 l 12.75 3 b 13.16 3 13.5 3.34 13.5 3.75 l 13.5 12.25 b 13.5 12.66 13.16 13 12.75 13 l 12.75 13 b 12.34 13 12 12.66 12 12.25 l 12 3.75 b 12 3.34 12.34 3 12.75 3",
    chevron = "m 6.22 4.22 b 6.51 3.93 6.99 3.93 7.28 4.22 l 10.53 7.47 b 10.82 7.76 10.82 8.24 10.53 8.53 l 7.28 11.78 b 6.98 12.06 6.52 12.05 6.24 11.76 b 5.95 11.48 5.94 11.02 6.22 10.72 l 8.94 8 l 6.22 5.28 b 5.93 4.99 5.93 4.51 6.22 4.22",
    minus = "m 3.75 7.25 l 12.25 7.25 b 12.66 7.25 13 7.59 13 8 b 13 8.41 12.66 8.75 12.25 8.75 l 3.75 8.75 b 3.34 8.75 3 8.41 3 8 b 3 7.59 3.34 7.25 3.75 7.25",
    plus = "m 8.75 3.75 l 8.75 7.25 l 12.25 7.25 b 12.66 7.25 13 7.59 13 8 b 13 8.41 12.66 8.75 12.25 8.75 l 8.75 8.75 l 8.75 12.25 b 8.75 12.66 8.41 13 8 13 b 7.59 13 7.25 12.66 7.25 12.25 l 7.25 8.75 l 3.75 8.75 b 3.34 8.75 3 8.41 3 8 b 3 7.59 3.34 7.25 3.75 7.25 l 7.25 7.25 l 7.25 3.75 b 7.25 3.34 7.59 3 8 3 b 8.41 3 8.75 3.34 8.75 3.75",
    speed = "m 2.85 12.76 b 0.28 9.97 0.4 5.64 3.12 3 b 5.84 0.36 10.16 0.36 12.88 3 b 15.6 5.64 15.72 9.97 13.15 12.76 b 12.87 13.06 12.4 13.08 12.09 12.8 b 11.79 12.52 11.77 12.05 12.05 11.74 b 14.06 9.55 13.97 6.15 11.83 4.08 b 9.7 2 6.3 2 4.17 4.08 b 2.03 6.15 1.94 9.55 3.95 11.74 b 4.23 12.05 4.21 12.52 3.91 12.8 b 3.6 13.08 3.13 13.06 2.85 12.76 m 8.58 8.97 b 8.32 9.3 7.85 9.34 7.53 9.08 b 7.2 8.82 7.16 8.35 7.42 8.03 l 9.67 5.28 b 9.93 4.95 10.4 4.91 10.72 5.17 b 11.05 5.43 11.09 5.9 10.83 6.22 l 8.58 8.97",
    audio = "m 2 6 l 2 6 b 2.41 6 2.75 6.34 2.75 6.75 l 2.75 9.25 b 2.75 9.66 2.41 10 2 10 l 2 10 b 1.59 10 1.25 9.66 1.25 9.25 l 1.25 6.75 b 1.25 6.34 1.59 6 2 6 m 5 3.5 l 5 3.5 b 5.41 3.5 5.75 3.84 5.75 4.25 l 5.75 11.75 b 5.75 12.16 5.41 12.5 5 12.5 l 5 12.5 b 4.59 12.5 4.25 12.16 4.25 11.75 l 4.25 4.25 b 4.25 3.84 4.59 3.5 5 3.5 m 8 1.5 l 8 1.5 b 8.41 1.5 8.75 1.84 8.75 2.25 l 8.75 13.75 b 8.75 14.16 8.41 14.5 8 14.5 l 8 14.5 b 7.59 14.5 7.25 14.16 7.25 13.75 l 7.25 2.25 b 7.25 1.84 7.59 1.5 8 1.5 m 11 3.5 l 11 3.5 b 11.41 3.5 11.75 3.84 11.75 4.25 l 11.75 11.75 b 11.75 12.16 11.41 12.5 11 12.5 l 11 12.5 b 10.59 12.5 10.25 12.16 10.25 11.75 l 10.25 4.25 b 10.25 3.84 10.59 3.5 11 3.5 m 14 6 l 14 6 b 14.41 6 14.75 6.34 14.75 6.75 l 14.75 9.25 b 14.75 9.66 14.41 10 14 10 l 14 10 b 13.59 10 13.25 9.66 13.25 9.25 l 13.25 6.75 b 13.25 6.34 13.59 6 14 6",
    chapters = "m 3.75 2 l 12.25 2 b 12.66 2 13 2.34 13 2.75 l 13 13.25 b 13 13.55 12.82 13.83 12.54 13.94 b 12.26 14.06 11.93 13.99 11.72 13.78 l 8 10.06 l 4.28 13.78 b 4.07 13.99 3.74 14.06 3.46 13.94 b 3.18 13.83 3 13.55 3 13.25 l 3 2.75 b 3 2.34 3.34 2 3.75 2",
    shot = "m 2.5 5 l 3.38 5 b 3.78 5 4.16 4.84 4.44 4.56 l 5.56 3.44 b 5.84 3.16 6.22 3 6.62 3 l 9.38 3 b 9.78 3 10.16 3.16 10.44 3.44 l 11.56 4.56 b 11.84 4.84 12.22 5 12.62 5 l 13.5 5 b 14.33 5 15 5.67 15 6.5 l 15 11.5 b 15 12.33 14.33 13 13.5 13 l 2.5 13 b 1.67 13 1 12.33 1 11.5 l 1 6.5 b 1 5.67 1.67 5 2.5 5 m 8 11.5 b 9.66 11.5 11 10.16 11 8.5 b 11 6.84 9.66 5.5 8 5.5 b 6.34 5.5 5 6.84 5 8.5 b 5 10.16 6.34 11.5 8 11.5 m 8 7 l 8 7 b 8.83 7 9.5 7.67 9.5 8.5 l 9.5 8.5 b 9.5 9.33 8.83 10 8 10 l 8 10 b 7.17 10 6.5 9.33 6.5 8.5 l 6.5 8.5 b 6.5 7.67 7.17 7 8 7",
    full = "m 3.5 5.75 b 3.5 6.16 3.16 6.5 2.75 6.5 b 2.34 6.5 2 6.16 2 5.75 l 2 2.75 b 2 2.34 2.34 2 2.75 2 b 3.16 2 3.5 2.34 3.5 2.75 l 3.5 5.75 m 2.75 3.5 b 2.34 3.5 2 3.16 2 2.75 b 2 2.34 2.34 2 2.75 2 l 5.75 2 b 6.16 2 6.5 2.34 6.5 2.75 b 6.5 3.16 6.16 3.5 5.75 3.5 l 2.75 3.5 m 10.25 3.5 b 9.84 3.5 9.5 3.16 9.5 2.75 b 9.5 2.34 9.84 2 10.25 2 l 13.25 2 b 13.66 2 14 2.34 14 2.75 b 14 3.16 13.66 3.5 13.25 3.5 l 10.25 3.5 m 12.5 2.75 b 12.5 2.34 12.84 2 13.25 2 b 13.66 2 14 2.34 14 2.75 l 14 5.75 b 14 6.16 13.66 6.5 13.25 6.5 b 12.84 6.5 12.5 6.16 12.5 5.75 l 12.5 2.75 m 12.5 10.25 b 12.5 9.84 12.84 9.5 13.25 9.5 b 13.66 9.5 14 9.84 14 10.25 l 14 13.25 b 14 13.66 13.66 14 13.25 14 b 12.84 14 12.5 13.66 12.5 13.25 l 12.5 10.25 m 13.25 12.5 b 13.66 12.5 14 12.84 14 13.25 b 14 13.66 13.66 14 13.25 14 l 10.25 14 b 9.84 14 9.5 13.66 9.5 13.25 b 9.5 12.84 9.84 12.5 10.25 12.5 l 13.25 12.5 m 5.75 12.5 b 6.16 12.5 6.5 12.84 6.5 13.25 b 6.5 13.66 6.16 14 5.75 14 l 2.75 14 b 2.34 14 2 13.66 2 13.25 b 2 12.84 2.34 12.5 2.75 12.5 l 5.75 12.5 m 3.5 13.25 b 3.5 13.66 3.16 14 2.75 14 b 2.34 14 2 13.66 2 13.25 l 2 10.25 b 2 9.84 2.34 9.5 2.75 9.5 b 3.16 9.5 3.5 9.84 3.5 10.25 l 3.5 13.25",
}

-- Advance widths of the two fonts' ASCII letters (1000 to the em): working out
-- where to cut a name must not cost a round trip to mpv for each try.
local function widths(list)
    local out, n = {}, 32
    for v in list:gmatch("%d+") do out[n], n = tonumber(v), n + 1 end
    return out
end
local ADVANCE = {
    [500] = widths("260,244,347,697,560,743,691,180,240,240,398,560,240,327,240,419,618,398,590,601,629,578,603,547,603,603,240,240,560,560,560,516,874,649,604,706,679,583,563,732,683,252,553,644,498,845,680,748,557,778,603,568,586,656,661,964,651,610,590,272,454,272,577,434,299,542,583,519,583,540,339,517,553,232,232,541,269,833,553,575,583,583,413,471,353,553,526,750,527,526,472,254,262,254,560"),
    [600] = widths("260,248,357,696,560,739,696,186,259,259,399,560,240,327,240,420,632,405,597,610,638,587,613,552,613,613,240,240,560,560,560,515,874,661,608,708,676,580,560,734,688,258,554,653,501,851,685,748,559,782,607,572,585,657,666,972,660,617,598,286,460,286,602,463,306,544,579,521,579,541,344,520,559,239,239,550,273,838,559,574,579,579,420,471,360,559,530,752,534,530,471,268,267,268,560"),
}

local LANGS = { ja = "Japanese", jpn = "Japanese", en = "English", eng = "English", de = "German", ger = "German",
    deu = "German", es = "Spanish", spa = "Spanish", fr = "French", fre = "French", fra = "French",
    it = "Italian", ita = "Italian", pt = "Portuguese", por = "Portuguese", ru = "Russian", rus = "Russian",
    ar = "Arabic", ara = "Arabic", zh = "Chinese", chi = "Chinese", zho = "Chinese", ko = "Korean", kor = "Korean",
    pl = "Polish", pol = "Polish", nl = "Dutch", nld = "Dutch", dut = "Dutch", tr = "Turkish", tur = "Turkish",
    th = "Thai", tha = "Thai", vi = "Vietnamese", vie = "Vietnamese", id = "Indonesian", ind = "Indonesian",
    ms = "Malay", may = "Malay", msa = "Malay", hi = "Hindi", hin = "Hindi", sv = "Swedish", swe = "Swedish",
    uk = "Ukrainian", ukr = "Ukrainian", he = "Hebrew", heb = "Hebrew" }

-- Curves ----------------------------------------------------------------

local function bezier(x1, y1, x2, y2)
    -- CSS cubic-bezier(), looked up in a table.
    local function at(t, a, b) return 3 * (1 - t) ^ 2 * t * a + 3 * (1 - t) * t ^ 2 * b + t ^ 3 end
    local list = {}
    for i = 0, 200 do
        local lo, hi = 0, 1
        for _ = 1, 20 do
            local mid = (lo + hi) / 2
            if at(mid, x1, x2) < i / 200 then lo = mid else hi = mid end
        end
        list[i] = at((lo + hi) / 2, y1, y2)
    end
    list[0], list[200], list[201] = 0, 1, 1
    return function(x)
        if x <= 0 then return 0 elseif x >= 1 then return 1 end
        local i = math.floor(x * 200)
        return list[i] + (list[i + 1] - list[i]) * (x * 200 - i)
    end
end

local OUT = bezier(.22, 1, .36, 1)           -- the app's menus
local SHEET = bezier(.32, .72, 0, 1)         -- the app's sheets
local LEAVE = bezier(.4, 0, .6, 1)

return function(look)

-- The look draws in a 720-high space that grows with the window. The cards
-- keep the size they have in the app instead, whatever the window: one unit
-- here is one of the app's pixels, Z of the look's units.
local Z, RES_Y = 1, 720
local function fit_size()
    local want = mp.get_property_number("display-hidpi-scale", 1) / look.scale()
    -- Never bigger than the controls, nor tiny on a TV that isn't scaled.
    RES_Y = math.floor(720 / math.max(0.6, math.min(1, want)) + 0.5)
    Z = 720 / RES_Y
end
local host = setmetatable({
    width = function() return math.floor(look.width() / Z + 0.5) end,
    scale = function() return look.scale() * Z end,
    mouse = function()
        local m = look.mouse()
        return { x = m.x / Z, y = m.y / Z, hover = m.hover }
    end,
    anchor = function(kind) local x = look.anchor(kind) return x and x / Z end,
    button_y = function() return look.button_y() / Z end,
    bottom = function() return look.bottom() / Z end,
}, { __index = look })

local M = {}
local layer = mp.create_osd_overlay("ass-events")
layer.z = 12
local now, moving, timer, last_draw = 0, false, nil, 0
local cards = {}                             -- drawn in this order; leaving ones too
local main, fly                              -- the open card and its submenu
local ev, hits                               -- the frame being drawn
local held                                   -- what the mouse button is down on
local state = {}                             -- sleep timer, Sub/Dub, Easy-read
local draw, close, open_button

local function info() return host.info() end
local function hush(kind, secs) if host.hush then host.hush(kind, secs or 0.35) end end

-- Motion ----------------------------------------------------------------

local function glide(set, key, to, dur, ease, from)
    -- set[key] on its way to `to`: starts there (or at `from`), and turns
    -- round from wherever it is.
    local t = set[key]
    if not t then
        t = { from = from or to, to = to, t0 = from and now or now - 100, dur = dur, ease = ease or OUT }
        set[key] = t
    elseif t.to ~= to then
        t.from, t.to, t.t0, t.dur, t.ease = t.now, to, now, dur, ease or OUT
    end
    local k = t.dur > 0 and (now - t.t0) / t.dur or 1
    if k < 1 then moving = true end
    t.now = k >= 1 and t.to or t.from + (t.to - t.from) * t.ease(k)
    return t.now
end

local function since(t0, delay, dur, ease)
    -- 0 to 1, for something that started at t0.
    local k = (now - t0 - delay) / dur
    if k < 1 then moving = true end
    return (ease or OUT)(k)
end

-- Drawing ---------------------------------------------------------------

local A, S, OX, OY, DY = 1, 1, 0, 0, 0       -- fade, scale around a point, shift
local CLIP = ""

local function snap(v) return math.floor(v * host.scale() + 0.5) / host.scale() end
local function px(x) x = OX + (x - OX) * S return S == 1 and snap(x) or x end
local function py(y) y = OY + (y - OY) * S + DY return S == 1 and DY == 0 and snap(y) or y end

local function rr(x, y, w, h, r, hole)
    local l, t, R, b = px(x), py(y), px(x + w), py(y + h)
    r = math.max(0, math.min(r * S, (R - l) / 2, (b - t) / 2))
    local c = r * 0.4477
    if hole then
        return string.format("m %.2f %.2f b %.2f %.2f %.2f %.2f %.2f %.2f l %.2f %.2f b %.2f %.2f %.2f %.2f %.2f %.2f "
            .. "l %.2f %.2f b %.2f %.2f %.2f %.2f %.2f %.2f l %.2f %.2f b %.2f %.2f %.2f %.2f %.2f %.2f ",
            l + r, t, l + c, t, l, t + c, l, t + r, l, b - r, l, b - c, l + c, b, l + r, b,
            R - r, b, R - c, b, R, b - c, R, b - r, R, t + r, R, t + c, R - c, t, R - r, t)
    end
    return string.format("m %.2f %.2f l %.2f %.2f b %.2f %.2f %.2f %.2f %.2f %.2f l %.2f %.2f b %.2f %.2f %.2f %.2f %.2f %.2f "
        .. "l %.2f %.2f b %.2f %.2f %.2f %.2f %.2f %.2f l %.2f %.2f b %.2f %.2f %.2f %.2f %.2f %.2f ",
        l + r, t, R - r, t, R - c, t, R, t + c, R, t + r, R, b - r, R, b - c, R - c, b, R - r, b,
        l + r, b, l + c, b, l, b - c, l, b - r, l, t + r, l, t + c, l + c, t, l + r, t)
end

local function ring(x, y, w, h, r, t) return rr(x, y, w, h, r) .. rr(x + t, y + t, w - 2 * t, h - 2 * t, r - t, true) end

local function hex(o) return string.format("%02X", math.floor(255 - 255 * math.max(0, math.min(1, o * A)) + 0.5)) end

local function fill(path, color, o, tags)
    if o * A < 0.002 then return end
    ev[#ev + 1] = string.format("{\\an7\\pos(0,0)\\bord0\\shad0%s\\1c&H%s&\\1a&H%s&%s\\p1}%s{\\p0}",
        CLIP, color, hex(o), tags or "", path)
end

local function clean(s)
    -- libass has no \\ escape: a zero-width no-break space after each
    -- backslash keeps \N, \n and \h in names literal (as mpv's osc.lua does).
    return (tostring(s or ""):gsub("\\", "\\\239\187\191"):gsub("{", "\\{"):gsub("}", "\\}"):gsub("[\r\n]+", " "))
end

local function write(x, y, an, size, weight, color, o, s, tags)
    if o * A < 0.01 or s == "" then return end
    if weight == 650 then
        -- The app's 650: the 600 font a hair thicker, in its own colour.
        weight, tags = 600, string.format("\\bord%.2f\\3c&H%s&\\3a&H%s&", 0.1 * S, color, hex(o)) .. (tags or "")
    end
    ev[#ev + 1] = string.format("{\\an%d\\pos(%.2f,%.2f)%s\\fn%s\\fs%.2f\\b0\\bord0\\shad0\\1c&H%s&\\1a&H%s&%s}%s",
        an, px(x), py(y), CLIP, FONT[weight] or weight, size * LINE * S, color, hex(o), tags or "", clean(s))
end

local function icon(name, x, y, color, o, size)
    local k = (size or 16) / 16 * S * 100
    ev[#ev + 1] = string.format("{\\an7\\pos(%.2f,%.2f)%s\\bord0\\shad0%s\\1c&H%s&\\1a&H%s&\\p1}%s{\\p0}",
        px(x), py(y), CLIP, k ~= 100 and string.format("\\fscx%.1f\\fscy%.1f", k, k) or "", color, hex(o), ICON[name])
end

local function channels(c) return tonumber(c:sub(1, 2), 16), tonumber(c:sub(3, 4), 16), tonumber(c:sub(5, 6), 16) end
local function mix(a, b, t)
    -- Two BGR colours, t of the way from a to b.
    local a1, a2, a3 = channels(a)
    local b1, b2, b3 = channels(b)
    local function m(x, y) return math.max(0, math.min(255, math.floor(x + (y - x) * t + 0.5))) end
    return string.format("%02X%02X%02X", m(a1, b1), m(a2, b2), m(a3, b3))
end

local function next_char(s, i)
    local b = s:byte(i)
    return i + (b >= 240 and 4 or b >= 224 and 3 or b >= 192 and 2 or 1)
end

local function measure(s, size, weight)
    local list, sum, i = ADVANCE[weight] or ADVANCE[600], 0, 1
    while i <= #s do
        local b = s:byte(i)
        sum = sum + (b < 128 and (list[b] or 0) or b < 0xE2 and 580 or b == 0xE2 and 600 or 1000)
        i = next_char(s, i)
    end
    return sum * size / 1000
end

local function fit(s, size, weight, room)
    -- Cut at the end with "…", like text-overflow: ellipsis.
    s = tostring(s or "")
    if measure(s, size, weight) <= room then return s end
    room = room - measure("…", size, weight)
    local list, sum, i = ADVANCE[weight] or ADVANCE[600], 0, 1
    while i <= #s do
        local b = s:byte(i)
        sum = sum + (b < 128 and (list[b] or 0) or b < 0xE2 and 580 or b == 0xE2 and 600 or 1000) * size / 1000
        if sum > room then break end
        i = next_char(s, i)
    end
    return (s:sub(1, i - 1):gsub("%s+$", "")) .. "…"
end

local function wrap(s, size, weight, room)
    -- One or two lines, the first broken at a space.
    s = tostring(s or "")
    if measure(s, size, weight) <= room then return { s } end
    local first = ""
    for word in s:gmatch("%S+") do
        local try = first == "" and word or first .. " " .. word
        if measure(try, size, weight) > room then break end
        first = try
    end
    if first == "" then return { fit(s, size, weight, room) } end
    return { first, fit(s:sub(#first + 1):gsub("^%s+", ""), size, weight, room) }
end

local function tick(x, y, color, o, part)
    -- The app's check, m3.75 8.75 2.75 2.75 5.5-7.25, drawn as far as `part`.
    if part <= 0.01 then return end
    local L1, L2, r = 3.889, 9.1, 0.875
    local len = (L1 + L2) * part
    local function capsule(x1, y1, x2, y2)
        local a, p = math.atan2(y2 - y1, x2 - x1), {}
        for i = 0, 8 do p[#p + 1] = { x2 + r * math.cos(a - 1.5708 + i * 0.3927), y2 + r * math.sin(a - 1.5708 + i * 0.3927) } end
        for i = 0, 8 do p[#p + 1] = { x1 + r * math.cos(a + 1.5708 + i * 0.3927), y1 + r * math.sin(a + 1.5708 + i * 0.3927) } end
        local out = {}
        for i, q in ipairs(p) do out[i] = string.format("%s %.2f %.2f", i == 1 and "m" or "l", q[1] * S, q[2] * S) end
        return table.concat(out, " ") .. " "
    end
    local k = math.min(1, len / L1)
    local path = capsule(3.75, 8.75, 3.75 + 2.75 * k, 8.75 + 2.75 * k)
    if len > L1 then
        k = (len - L1) / L2
        path = path .. capsule(6.5, 11.5, 6.5 + 5.5 * k, 11.5 - 7.25 * k)
    end
    ev[#ev + 1] = string.format("{\\an7\\pos(%.2f,%.2f)%s\\bord0\\shad0\\1c&H%s&\\1a&H%s&\\p1}%s{\\p0}",
        px(x), py(y), CLIP, color, hex(o), path)
end

-- Episode stills ----------------------------------------------------------
-- mpv shows raw pictures over the drawings (overlay-add). A helper mpv turns
-- the hub's jpgs into them: right size, round corners, and the same picture
-- LEVELS times, each a bit clearer, as such a picture has no fade of its own.

local stills = { ready = {}, wanted = {}, files = {}, shown = {}, serial = 0 }

local function windows()
    return package.config:sub(1, 1) == "\\"
end

local function temp_name()
    -- player-thumb.lua clears "ah-thumb-<pid>-*" left by a player that died.
    local dir = windows() and (os.getenv("TEMP") or os.getenv("TMP") or ".") or os.getenv("XDG_RUNTIME_DIR")
    if not dir or dir == "" then dir = "/tmp" end
    stills.serial = stills.serial + 1
    local pid = utils.getpid and utils.getpid() or math.floor(mp.get_time() * 1000)
    return string.format("%s%sah-thumb-%s-still-%d.bgra", dir:gsub("[/\\]+$", ""), windows() and "\\" or "/", pid, stills.serial)
end

local function make_stills()
    if stills.busy or #stills.wanted == 0 or not mp.command_native_async then return end
    local list, w, h = stills.wanted, stills.w, stills.h
    stills.wanted = {}
    local out, r = temp_name(), 7 * host.scale()
    local player = mp.get_property_native("user-data/frontend/process-path")
    local y, a = string.format("mod(Y,%d)", h), nil
    a = string.format("clip(%.1f-hypot(max(0,%.1f-min(X+.5,%d-X-.5)),max(0,%.1f-min(%s+.5,%d-%s-.5))),0,1)*(floor(Y/%d)+1)/%d",
        r + 0.5, r, w, r, y, h, y, h, LEVELS)
    local function plane(c) return string.format("%s='%s(X,%s)*%s'", c, c, y, a) end
    local args = { type(player) == "string" and player ~= "" and player or "mpv", "--no-config", "--no-terminal", "--really-quiet",
        "--msg-level=all=no", "--load-scripts=no", "--osc=no", "--ytdl=no", "--no-audio", "--no-sub", "--hwdec=no",
        "--load-stats-overlay=no", "--load-osd-console=no", "--load-auto-profiles=no", "--image-display-duration=0",
        string.format("--vf=lavfi=[scale=%d:%d:force_original_aspect_ratio=increase:flags=lanczos,crop=%d:%d,format=gbrap,pad=%d:%d:0:0,"
            .. "geq=%s:%s:%s:a='255*%s',format=bgra]", w, h, w, h, w, h * LEVELS, plane("r"), plane("g"), plane("b"), a),
        "--ovc=rawvideo", "--of=rawvideo", "--o=" .. out }
    if mp.get_property_native("media-controls") ~= nil then args[#args + 1] = "--media-controls=no" end
    args[#args + 1] = "--"
    for _, path in ipairs(list) do args[#args + 1] = path end
    stills.busy = true
    stills.files[out] = true
    mp.command_native_async({ name = "subprocess", playback_only = false, args = args }, function()
        stills.busy = false
        local got = utils.file_info(out)
        -- One picture that didn't open would shift all after it: then each
        -- one gets its own try, and the bad one stays an empty box.
        if got and got.size == w * h * 4 * LEVELS * #list then
            for i, path in ipairs(list) do
                stills.ready[path .. "|" .. w] = { file = out, at = (i - 1) * w * h * 4 * LEVELS, w = w, h = h, born = mp.get_time() }
            end
        elseif #list > 1 then
            for _, path in ipairs(list) do stills.alone = stills.alone or {}; stills.alone[#stills.alone + 1] = path end
        end
        if #stills.wanted == 0 and stills.alone and #stills.alone > 0 then stills.wanted = { table.remove(stills.alone) } end
        make_stills()
        if draw then draw() end
    end)
end

local function ask_still(path)
    local w, h = math.floor(STILL_W * host.scale() + 0.5), math.floor(STILL_H * host.scale() + 0.5)
    if stills.w ~= w then stills.w, stills.h, stills.asked, stills.wanted, stills.alone = w, h, {}, {}, nil end
    if not stills.asked[path] then
        stills.asked[path] = true
        if utils.file_info(path) then stills.wanted[#stills.wanted + 1] = path end
    end
    return stills.ready[path .. "|" .. w]
end

local function still(path, x, y, top, bottom, o)
    -- The box it will sit in, then the picture, cut to [top, bottom].
    fill(rr(x, y, STILL_W, STILL_H, 7), "302A29", o)
    if type(path) ~= "string" then return end
    local pic = ask_still(path)
    if not pic then return end
    local k = host.scale()
    local level = math.floor(o * A * since(pic.born, 0, 0.18) * LEVELS + 0.5)
    -- While the card itself still grows the picture keeps its size, centred.
    local X, Y = math.floor(px(x + STILL_W / 2) * k - pic.w / 2 + 0.5), math.floor(py(y + STILL_H / 2) * k - pic.h / 2 + 0.5)
    local cut = math.max(0, math.ceil(top * k) - Y)
    local h = math.min(pic.h, math.floor(bottom * k) - Y) - cut
    if level < 1 or h < 1 or #stills.now >= STILL_IDS then return end
    stills.now[#stills.now + 1] = { X, Y + cut, pic.file, pic.at + ((level - 1) * pic.h + cut) * pic.w * 4, "bgra", pic.w, h, pic.w * 4 }
end

local function show_stills()
    if not mp.command_native_async then return end
    for i = 1, STILL_IDS do
        local want, key = stills.now[i], nil
        key = want and table.concat(want, "|") or nil
        if key ~= stills.shown[i] then
            stills.shown[i] = key
            if want then
                mp.command_native_async({ "overlay-add", STILL_ID + i - 1, unpack(want) }, function() end)
            else
                mp.command_native_async({ "overlay-remove", STILL_ID + i - 1 }, function() end)
            end
        end
    end
end

-- The blurred picture behind a card (player-glass.glsl) -----------------
-- Every change renders the frame anew, slow with heavy upscaling shaders, so
-- the blur never moves: a card travels as a solid one and turns to glass once
-- it has arrived.

local glass = { on = false, key = "" }

local function glass_ok()
    -- Asked again until it's a yes: the picture's window may not be up yet.
    glass.ok = glass.ok or mp.get_property("current-vo") == "gpu-next" and utils.file_info(host.glass) ~= nil
    return glass.ok
end

local function set_glass(a, b)
    if not a and not glass.on or a and not glass_ok() then return end
    local k, key = host.scale(), ""
    -- The shader counts from the video's corner, which black bars push in.
    local osd = mp.get_property_native("osd-dimensions") or {}
    local bars = { math.max(0, osd.ml or 0), math.max(0, osd.mt or 0), 0, 0 }
    local set = {}
    for name, box in pairs({ ah = a or false, bh = b or false }) do
        for i, side in ipairs({ "x", "y", "w", "h" }) do
            set[name .. "_" .. side] = box and string.format("%.1f", math.floor(box[i] * k + 0.5) - bars[i]) or "0"
        end
    end
    set.ah_r, set.ah_blur = string.format("%.1f", RADIUS * k), string.format("%.1f", 36 * k)
    for _, n in ipairs({ "ah_x", "ah_y", "ah_w", "ah_h", "bh_x", "bh_y", "bh_w", "bh_h", "ah_r" }) do key = key .. set[n] .. "," end
    if not a then key = "" end
    if key == glass.key then return end
    glass.key = key
    if a then
        -- The user's own shader options stay as they are.
        local all = mp.get_property_native("glsl-shader-opts") or {}
        for n, v in pairs(set) do all[n] = v end
        mp.set_property_native("glsl-shader-opts", all)
        if not glass.on then mp.commandv("change-list", "glsl-shaders", "append", host.glass) end
        glass.on = true
    elseif glass.on then
        mp.commandv("change-list", "glsl-shaders", "remove", host.glass)
        glass.on = false
    end
end

-- What is in the menus --------------------------------------------------

function M.track_name(t)
    -- "English", and what the file calls the track ("Signs & Songs").
    -- A subtitle file loaded beside the video is named after itself by mpv.
    local lang = type(t.lang) == "string" and t.lang:lower():match("^%a+") or nil
    lang = lang and lang ~= "und" and (LANGS[lang] or t.lang) or nil
    local title = type(t.title) == "string" and t.title ~= "" and t.title or nil
    if title and t.external then
        local file = tostring(t["external-filename"] or ""):gsub("[?#].*$", ""):match("[^/\\]+$")
        if title == file or title:lower():match("%.%a%a%a%a?$") then title = nil end
    end
    if title and lang and title:lower():find(lang:lower(), 1, true) then lang, title = title, nil end
    if lang then return lang, title end
    if title then return title end
    return t.external and "Subtitle file" or ("Track " .. tostring(t.id)), nil
end

local function tracks(kind)
    local rows, seen = {}, {}
    for _, t in ipairs(mp.get_property_native("track-list") or {}) do
        if t.type == kind and not t.albumart then
            local name, more = M.track_name(t)
            -- Two alike get a number, or nobody could tell them apart.
            local same = name .. "|" .. (more or "")
            seen[same] = (seen[same] or 0) + 1
            if seen[same] > 1 then more = (more and more .. " " or "") .. seen[same] end
            rows[#rows + 1] = { label = name, more = more, tick = true, on = t.selected == true, stay = true, id = kind .. t.id,
                run = function()
                    hush(kind == "sub" and "subs" or "audio")
                    mp.set_property_number(kind == "sub" and "sid" or "aid", t.id)
                end }
        end
    end
    return rows
end

local function current(rows)
    for _, r in ipairs(rows) do if r.on then return r.label end end
end

local function delay_row(prop, limit)
    local v = mp.get_property_number(prop, 0)
    v = math.floor(v * 100 + 0.5) / 100
    if math.abs(v) < 0.005 then v = 0 end
    return { step = true, label = "Delay", id = prop, value = v,
        shown = v == 0 and "0 s" or string.format("%s%.2f s", v > 0 and "+" or "−", math.abs(v)),
        set = function(n)
            hush(prop)
            mp.set_property_number(prop, math.max(-limit, math.min(limit, math.floor(n * 20 + 0.5) / 20)))
        end }
end

local function version_row()
    -- Sub or dub (TODO 153): the hub says what this episode can switch to
    -- (info.audio); a pick goes to it through user-data, like the sleep timer,
    -- and the note at the top (skip-credits.lua) shows it loading.
    local a = info().audio
    if type(a) ~= "table" or type(a.options) ~= "table" or #a.options < 2 then return nil end
    local items = {}
    for _, m in ipairs(a.options) do
        items[#items + 1] = { text = m == "dub" and "Dub" or "Sub", on = (state.want or a.current) == m, run = function()
            state.audio_asked = (state.audio_asked or 0) + 1
            state.want = m ~= a.current and m or nil
            mp.set_property_native("user-data/anime-hub/audio", m .. " " .. state.audio_asked)
            if m ~= a.current then
                -- It stops at once: the other language takes over from this spot.
                if not state.paused and not mp.get_property_native("pause") then
                    state.paused = true
                    mp.set_property_native("pause", true)
                end
                mp.commandv("script-message", "anime-hub-switch", utils.format_json({ state = "loading",
                    text = m == "dub" and "Loading the English dub…" or "Loading the Japanese audio…" }))
            end
        end }
    end
    return { seg = items, id = "version" }
end

local function picks(id, title, prop, list)
    -- One of a few values for an mpv option. `list`: { shown, set, is(value) }.
    local v, items = mp.get_property_number(prop), {}
    if not v then
        local s = mp.get_property(prop) or ""
        local a, b = s:match("^(%d+):(%d+)$")
        v = a and tonumber(a) / tonumber(b) or tonumber(s) or 0
    end
    for _, p in ipairs(list) do
        items[#items + 1] = { text = p[1], on = p[3](v), run = function()
            if prop == "video-aspect-override" then hush("aspect") end
            mp.set_property(prop, p[2])
        end }
    end
    return { seg = items, id = id, title = title }
end

local function near(n) return function(v) return math.abs(v - n) < 0.015 end end

local function sleep_row()
    local minutes, items = state.sleep or 0, {}
    for _, m in ipairs({ 0, 30, 60, 90 }) do
        items[#items + 1] = { text = m == 0 and "Off" or (m .. "m"), on = minutes == m, run = function()
            state.sleep, state.sleep_end = m, m > 0 and mp.get_time() + m * 60 or nil
            state.sleep_asked = (state.sleep_asked or 0) + 1
            -- The hub keeps the time, so it survives the next episode. A new
            -- number each pick: the same minutes picked twice still count.
            mp.set_property_native("user-data/anime-hub/sleep", m + state.sleep_asked / 1000)
        end }
    end
    local left = state.sleep_end and math.ceil((state.sleep_end - mp.get_time()) / 60)
    return { seg = items, id = "sleep", title = "Sleep timer", note = left and left > 0 and (left .. "m left") or nil }
end

local function speed_text(v)
    return (string.format("%.2f", v):gsub("0+$", ""):gsub("%.$", "")) .. "×"
end

local function speed_row()
    return { speed = true, id = "speed", value = mp.get_property_number("speed", 1), set = function(v, exact)
        hush("speed")
        mp.set_property_number("speed", exact and v or math.max(0.5, math.min(2, math.floor(v * 20 + 0.5) / 20)))
    end }
end

local function easy_rows(rows)
    local er = state.easy or (type(info().easy_read) == "table" and info().easy_read) or { on = false, anchors = "bigger" }
    local function send(patch)
        state.easy = { on = er.on == true, anchors = er.anchors or "bigger" }
        for k, v in pairs(patch) do state.easy[k] = v end
        state.easy_asked = (state.easy_asked or 0) + 1
        local msg = utils.format_json({ on = state.easy.on, anchors = state.easy.anchors, seq = state.easy_asked })
        mp.commandv("script-message", "anime-hub-easyread", msg)
        mp.set_property_native("user-data/anime-hub/easyread", msg)
    end
    rows[#rows + 1] = { switch = true, label = "Easy-read", id = "easy", on = er.on == true, run = function() send({ on = not er.on }) end, stay = true }
    if er.on then
        local items = {}
        for _, p in ipairs({ { "Off", "off" }, { "Bigger", "bigger" }, { "Bold", "bold" }, { "Both", "both" } }) do
            items[#items + 1] = { text = p[1], on = (er.anchors or "bigger") == p[2], run = function() send({ anchors = p[2] }) end }
        end
        rows[#rows + 1] = { seg = items, id = "anchors", title = "Word starts" }
    end
end

-- "Sharper video" (player-sharp.lua does it and says what it did; the hub saves the pick).
local function sharp_row(rows)
    local now = mp.get_property_native("user-data/anime-hub/sharp-now")
    if type(now) ~= "table" then return end
    local items, name = {}, ""
    local picks = { { "Off", now.own and "none" or "off" }, { "Light", "light" }, { "Medium", "medium" }, { "Strong", "strong" }, { "Max", "max" } }
    if now.own then table.insert(picks, 2, { "My own", "off" }) end -- shaders from the user's mpv.conf
    for _, p in ipairs(picks) do
        if p[2] == now.mode then name = p[1] end
        -- The one that runs is marked: a pick this PC can't do says why below.
        items[#items + 1] = { text = p[1], on = (now.drawn or now.mode) == p[2], run = function()
            state.sharp_asked = (state.sharp_asked or 0) + 1
            mp.commandv("script-message", "anime-hub-sharp", p[2])
            mp.set_property("user-data/anime-hub/sharp", p[2] .. " " .. state.sharp_asked)
        end }
    end
    local note = nil
    if now.mode ~= "off" and now.mode ~= "none" and now.no ~= "" then note = now.no == "HDR" and "not for HDR" or "only up to 1080p"
    elseif now.why == "memory" then note = "graphics memory full"
    elseif now.why == "slow" then note = name .. " is too slow here" end
    rows[#rows + 1] = { seg = items, id = "sharp", title = "Sharper video", note = note }
end

local function shown_chapters()
    local rows, at = {}, mp.get_property_number("chapter", -1)
    for i, c in ipairs(mp.get_property_native("chapter-list") or {}) do
        if c.title ~= "Episode" then
            local name = type(c.title) == "string" and c.title ~= "" and c.title or ("Chapter " .. i)
            rows[#rows + 1] = { label = name, note = host.clock(c.time), tick = true, on = i - 1 == at, stay = true, id = "c" .. i,
                run = function()
                    hush("seek", 0.45)
                    hush("chapter", 0.45)
                    mp.commandv("seek", tostring(c.time), "absolute+exact")
                end }
        end
    end
    return rows
end

local function has_episodes() return type(info().episodes) == "table" and #info().episodes > 0 end

local function episode_rows()
    local rows, pictures, files, online, titles = {}, false, false, false, false
    for _, e in ipairs(info().episodes or {}) do
        if type(e.still) == "string" then pictures = true end
        if e.online then online = true else files = true end
        if type(e.title) == "string" and e.title ~= "" then titles = true end
    end
    for _, e in ipairs(info().episodes or {}) do
        local named = type(e.title) == "string" and e.title ~= ""
        local here = e.id == info().current
        rows[#rows + 1] = { episode = true, pictures = pictures, still = e.still, id = "e" .. tostring(e.id), on = here,
            number = named and tostring(e.number) or nil, titles = titles, label = named and e.title or "Episode " .. tostring(e.number),
            watched = e.watched and not here, note = online and files and e.online and "online" or nil,
            run = not here and function() mp.commandv("script-message", "anime-hub-go", e.id) end or nil }
    end
    return rows
end

-- The key Settings → mpv → Keys gave an action, as the menu shows it.
local KEY_SHOWN = { MBTN_MID = "Middle click", MBTN_BACK = "Back button", MBTN_FORWARD = "Forward button", SPACE = "Space",
    ENTER = "Enter", TAB = "Tab", BS = "Bksp", DEL = "Del", INS = "Ins", HOME = "Home", END = "End", PGUP = "PgUp",
    PGDWN = "PgDn", UP = "↑", DOWN = "↓", LEFT = "←", RIGHT = "→", ESC = "Esc", SHARP = "#" }
local function key_of(action, default)
    local prefs = info().prefs
    local all = type(prefs) == "table" and type(prefs.keys) == "table" and prefs.keys.all
    local key = type(all) == "table" and all[action]
    if type(key) ~= "string" then return default end
    if key == "" then return nil end
    local mods, base = key:match("^(.-)([^+]+)$")
    if key:sub(-1) == "+" then mods, base = key:sub(1, -2), "+" end
    base = KEY_SHOWN[base] or base
    if #base == 1 and mods == "" and base:match("%l") then base = base:upper()
    elseif #base == 1 and base:match("%u") then mods = mods .. "Shift+" end
    return (mods or "") .. base
end

local function line() return { sep = true } end
local CONTENT = {}

function CONTENT.subs()
    local rows = { { label = "Off", tick = true, on = not mp.get_property_native("sid"), stay = true, id = "off", run = function()
        hush("subs")
        mp.set_property("sid", "no")
    end } }
    for _, r in ipairs(tracks("sub")) do rows[#rows + 1] = r end
    rows[#rows + 1] = line()
    rows[#rows + 1] = delay_row("sub-delay", 10)
    easy_rows(rows)
    return rows
end

function CONTENT.audio()
    local rows, list, version = {}, tracks("audio"), version_row()
    if version then rows[1] = version end
    -- With Sub/Dub above, a single track would only say the same again.
    if not (version and #list < 2) then for _, r in ipairs(list) do rows[#rows + 1] = r end end
    if #list == 0 then rows[#rows + 1] = { text = "No audio in this file" } end
    if not (version and #list < 2) then rows[#rows + 1] = line() end
    rows[#rows + 1] = delay_row("audio-delay", 2)
    return rows
end

function CONTENT.speed() return { speed_row(), sleep_row() } end

function CONTENT.picture()
    local rows = { picks("shape", "Shape", "video-aspect-override", {
            { "Auto", "-1", function(v) return v <= 0 end }, { "16:9", "16:9", near(16 / 9) },
            { "4:3", "4:3", near(4 / 3) }, { "21:9", "2.35", near(2.35) } }),
        { switch = true, label = "Fill screen", id = "fill", on = mp.get_property_number("panscan", 0) >= 0.5, stay = true, run = function()
            mp.set_property("panscan", mp.get_property_number("panscan", 0) >= 0.5 and "0" or "1")
        end } }
    sharp_row(rows)
    return rows
end

function CONTENT.tune()
    local rows = {}
    -- A look without room for their buttons: they open from here.
    for _, x in ipairs({ { "subs", "Subtitles", "sub" }, { "audio", "Audio", "audio" } }) do
        if not host.anchor(x[1]) then
            rows[#rows + 1] = { icon = x[1], label = x[2], value = current(tracks(x[3])) or "Off", chevron = true, stay = true,
                id = x[1], run = function() open_button(x[1]) end }
        end
    end
    if #rows > 0 then rows[#rows + 1] = line() end
    rows[#rows + 1] = speed_row()
    rows[#rows + 1] = sleep_row()
    for _, r in ipairs(CONTENT.picture()) do rows[#rows + 1] = r end
    return rows
end

function CONTENT.episodes() return episode_rows() end
CONTENT.chapters = shown_chapters

local function list_tab(tab) return function() M.toggle("list", tab) end end

function CONTENT.context()
    local paused, rows = mp.get_property_bool("pause"), {}
    local function add(r) rows[#rows + 1] = r end
    for _, e in ipairs(info().episodes or {}) do
        if e.id == info().current then
            add({ head = true, still = e.still, over = info().episode, title = type(e.title) == "string" and e.title ~= "" and e.title or info().title })
        end
    end
    add({ icon = paused and "play" or "pause", label = paused and "Play" or "Pause", first = true, key = key_of("pause", "Space"), id = "play",
        run = function() mp.commandv("cycle", "pause") end })
    add(line())
    local speed = mp.get_property_number("speed", 1)
    add({ icon = "subs", label = "Subtitles", value = current(tracks("sub")) or "Off", sub = "subs", id = "subs" })
    add({ icon = "audio", label = "Audio", value = current(tracks("audio")), sub = "audio", id = "audio" })
    add({ icon = "speed", label = "Speed and sleep", value = speed_text(speed), sub = "speed", id = "speed" })
    add({ icon = "picture", label = "Picture", sub = "picture", id = "picture" })
    add(line())
    if has_episodes() then add({ icon = "list", label = "Episodes", id = "episodes", stay = true, run = list_tab("episodes") }) end
    if #shown_chapters() > 0 then add({ icon = "chapters", label = "Chapters", id = "chapters", stay = true, run = list_tab("chapters") }) end
    add({ icon = "next", label = "Finish episode", key = "Enter", id = "finish", run = function() mp.commandv("script-message", "anime-hub-finish") end })
    add({ icon = "shot", label = "Screenshot", key = key_of("screenshot", "S"), id = "shot", run = function()
        -- Once the card is gone, or a picture of the whole window shows it.
        mp.add_timeout(0.2, function()
            mp.commandv("screenshot")
            if host.say then host.say("shot", "Screenshot saved") end
        end)
    end })
    add({ icon = "full", label = "Fullscreen", key = key_of("fullscreen", "F"), id = "full", run = function() mp.commandv("cycle", "fullscreen") end })
    return rows
end

-- Laying a card out -------------------------------------------------------
-- A view is one menu's rows with its own scroll, highlight and motion; a card
-- is the box it sits in. Another button's menu is a new view in the same card.

local function new_view(kind)
    return { kind = kind, born = now, move = {}, scroll = 0, rows = CONTENT[kind]() }
end

local function height(r, w)
    if r.sep then return 9 end
    if r.head then
        r.room = w - 10 - (type(r.still) == "string" and STILL_W + 11 or 0)
        r.lines = r.lines or wrap(r.title, 15, 600, r.room)
        return math.max(STILL_H, 16 + 18 * #r.lines) + 4 + 9 + 1 + 5
    end
    if r.seg then return (r.title and 26 or 4) + 38 + 4 end
    if r.speed then return 84 end
    if r.episode then return r.pictures and 54 or 34 end
    if r.step or r.switch then return 36 end
    return 34
end

local function lay_out(v, w)
    local y = 0
    for i, r in ipairs(v.rows) do
        r.y, r.h = y, height(r, w - 2 * PAD)
        y = y + r.h + (i < #v.rows and GAP or 0)
    end
    v.height = y
end

local function can_focus(r) return r.run or r.seg or r.step or r.speed or r.sub or r.episode end

local function tabs_of(card)
    -- Episodes and Chapters share one card, when there are both.
    return card.kind == "list" and has_episodes() and #shown_chapters() > 0
end

local function width_of(card)
    -- Wider when a row of words would stand too close: 9 px beside each.
    local w = card.kind == "list" and LIST_W or WIDTH
    for _, r in ipairs(card.view.rows) do
        local need = 2 * PAD + 14 -- draw_seg's own edges
        for _, p in ipairs(r.seg or {}) do need = need + measure(p.text, 13, 600) + 18 end
        w = math.max(w, math.ceil(need))
    end
    return math.min(w, host.width() - 24)
end

local TABS_H = 43
local function place(card)
    -- Where the card belongs right now: x, y, w, h.
    local v, W = card.view, host.width()
    local w = width_of(card)
    lay_out(v, w)
    local extra = tabs_of(card) and TABS_H or 0
    if card.kind == "context" or card.kind == "fly" then
        local h = v.height + 2 * PAD
        v.view_h = v.height
        local x, y = card.x, card.y
        -- Above the controls when it fits there: they would shine through.
        local low = h <= host.bottom() - 8 and host.bottom() or RES_Y - 8
        if card.kind == "fly" then
            local p = card.parent.box
            x, y = p[1] + p[3] + 4, p[2] + card.parent.view.rows[card.row_at].y
            card.left = x + w > W - 8
            if card.left then x = p[1] - w - 4 end
        else
            if not card.side then card.side, card.up = x + w > W - 8, y + h > low end
            if card.side then x = x - w end
        end
        return math.max(8, math.min(W - w - 8, x)), math.max(8, math.min(low - h, y)), w, h
    end
    local cx = host.anchor(card.kind) or host.anchor("tune") or W / 2
    v.view_h = math.min(v.height, 400)
    local h = v.view_h + extra + 2 * PAD
    -- In line with the look's own edges, where there is room for that.
    local edge = (look.side or 12) / Z
    if w + 2 * edge > W then edge = 12 end
    return math.max(edge, math.min(W - w - edge, cx - w / 2)), host.bottom() - h, w, h
end

local function limit(v) return math.max(0, v.height - v.view_h) end

local function show_row(v, i)
    -- Scroll just far enough that row i is clear of the faded edges.
    local r = v.rows[i]
    if not r or not v.view_h then return end
    v.scroll = math.max(0, math.min(limit(v), math.min(r.y - 30, math.max(v.scroll, r.y + r.h + 36 - v.view_h))))
end

-- Drawing a card ----------------------------------------------------------

local function add_hit(x, y, w, h, f)
    f.x, f.y, f.w, f.h = x, y, w, h
    hits[#hits + 1] = f
end

local function over(x, y, w, h)
    local m = host.mouse()
    return m.hover ~= false and m.x >= x and m.x < x + w and m.y >= y and m.y < y + h
end

local function accent() return host.accent() end

local function draw_seg(v, r, x, y, w, live, o, id)
    -- .plseg: the picked one's pill glides.
    local ac = accent()
    fill(rr(x, y, w, 38, 11), WHITE, 0.06 * o)
    fill(ring(x, y, w, 38, 11, 1), WHITE, 0.06 * o)
    -- Equal parts; when a word gets too little air in one, each takes what its word needs.
    local n, at, need, wide = #r.seg, nil, 0, 0
    local each, left = {}, {}
    for i, p in ipairs(r.seg) do
        if p.on then at = i end
        each[i] = measure(p.text, 13, 600)
        need, wide = need + each[i], math.max(wide, each[i])
    end
    for i = 1, n do
        each[i] = wide + 12 <= (w - 6) / n and (w - 6) / n or each[i] + (w - 6 - need) / n
        left[i] = i == 1 and x + 3 or left[i - 1] + each[i - 1]
    end
    local shown = glide(v.move, id .. "/on", at and 1 or 0, 0.12)
    if at then v.move[id .. "/last"] = { now = at } end
    at = at or (v.move[id .. "/last"] or { now = 1 }).now
    at = math.min(at, n)
    local gx, gw = x + glide(v.move, id, left[at] - x, 0.2), glide(v.move, id .. "/wide", each[at], 0.2)
    fill(rr(gx, y + 3, gw, 32, 8), mix(WHITE, ac, 0.796), 0.377 * o * shown)
    fill(ring(gx, y + 3, gw, 32, 8, 1), mix(WHITE, ac, 0.885), 0.43 * o * shown)
    for i, p in ipairs(r.seg) do
        local bx, bw = left[i], each[i]
        local hot = live and over(bx, y, bw, 38)
        local lit = glide(v.move, id .. "/" .. i, (p.on or hot) and 1 or 0, 0.16)
        local down = held and held.id == id .. "/" .. i
        local s = glide(v.move, id .. "/press" .. i, down and 0.95 or 1, 0.08)
        write(bx + bw / 2, y + 19, 5, 13 * s, p.on and 600 or 500, WHITE, (0.68 + 0.32 * lit) * o, p.text)
        if live then add_hit(bx, y, bw, 38, { run = p.run, stay = true, id = id .. "/" .. i }) end
    end
end

local function draw_switch(v, r, x, y, o)
    local on = glide(v.move, r.id, r.on and 1 or 0, 0.24)
    local down = held and held.id == r.id
    local wide = 16 + 3 * glide(v.move, r.id .. "/held", down and 1 or 0, 0.12)
    fill(rr(x, y, 38, 22, 11), mix("302A29", accent(), math.min(1, on * 1.3)), o)
    fill(ring(x, y, 38, 22, 11, 1), WHITE, 0.12 * (1 - on) * o)
    fill(rr(x + 3 + on * (32 - wide), y + 3, wide, 16, 8), mix("C6C9C9", WHITE, on), o)
end

local function draw_step(v, r, x, y, w, live, o)
    -- − value +: hold to keep going, scroll over it, click the value for zero.
    local right = x + w - 4
    for _, b in ipairs({ { right - 28, 1, "plus" }, { right - 28 - 66 - 28, -1, "minus" } }) do
        local id = r.id .. b[3]
        local hot, down = live and over(b[1], y + 4, 28, 28), held and held.id == id
        local lit = glide(v.move, id, hot and 1 or 0, 0.12)
        fill(rr(b[1], y + 4, 28, 28, 8), WHITE, (0.1 * lit + (down and 0.06 or 0)) * o)
        local s = 16 * glide(v.move, id .. "/press", down and 0.86 or 1, 0.08)
        icon(b[3], b[1] + 14 - s / 2, y + 18 - s / 2, INK, (0.66 + 0.34 * lit) * o, s)
        if live then
            add_hit(b[1], y + 4, 28, 28, { id = id, stay = true, again = true, run = function()
                r.set(mp.get_property_number(r.id, 0) + b[2] * 0.05)
            end })
        end
    end
    local cx, was = right - 28 - 33, v.move[r.id .. "/value"]
    if not was then
        was = { to = r.value, shown = r.shown, t0 = -10, dir = 1 }
        v.move[r.id .. "/value"] = was
    elseif was.to ~= r.value then
        -- The new number rolls in; while one is still rolling it just changes.
        if now - was.t0 > 0.2 then was.old, was.t0 = was.shown, now end
        was.dir = r.value > was.to and 1 or -1
        was.to, was.shown = r.value, r.shown
    end
    local k = since(was.t0, 0, 0.2)
    local zero = r.value == 0 and 0.6 or 1
    if k < 1 and was.old then write(cx, y + 18 - 8 * was.dir * k, 5, 13, 600, INK, (1 - k) * (1 - k) * o, was.old) end
    write(cx, y + 18 + 8 * was.dir * (1 - k), 5, 13, 600, INK, zero * k * o, r.shown)
    if live then
        add_hit(x, y, right - 122 - x, 36, { stay = true, wheel = true })
        add_hit(cx - 33, y + 4, 66, 28, { id = r.id, stay = true, run = function() r.set(0) end })
        v.wheel = { y = y, h = 36, x = x, w = w, turn = function(by) r.set(mp.get_property_number(r.id, 0) + by * 0.05) end }
    end
end

local SPEEDS = { 0.5, 1, 1.25, 1.5, 2 }
local function draw_speed(v, r, x, y, w, live, o)
    write(x + 6, y + 13, 4, 11, 600, INK, 0.58 * o, "SPEED", "\\fsp0.66")
    -- The first and last speed stand under the card's own text edges.
    local cy, sx = y + 40, x + 6 + measure(speed_text(SPEEDS[1]), 12, 500) / 2
    local sw = x + w - 6 - measure(speed_text(SPEEDS[#SPEEDS]), 12, 500) / 2 - sx
    local function at(s) return sx + sw * math.max(0, math.min(1, (s - 0.5) / 1.5)) end
    local dragging = held and held.id == "speed"
    local pos = glide(v.move, "speed", at(r.value) - sx, dragging and 0 or 0.24, SHEET) + sx
    local one = at(1)
    fill(rr(sx - 2, cy - 2, sw + 4, 4, 2), WHITE, 0.14 * o)
    if math.abs(pos - one) > 0.5 then fill(rr(math.min(pos, one), cy - 2, math.abs(pos - one), 4, 2), accent(), o) end
    local hot = glide(v.move, "speed/hot", live and (dragging or over(sx - 12, cy - 13, sw + 24, 26)) and 1 or 0, 0.15)
    local k = 8 * glide(v.move, "speed/held", dragging and 1.15 or 1, 0.15)
    if hot > 0.01 then fill(rr(pos - k - 5, cy - k - 5, 2 * k + 10, 2 * k + 10, k + 5), accent(), 0.18 * hot * o) end
    fill(rr(pos - k, cy - k, 2 * k, 2 * k, k), accent(), o)
    fill(rr(pos - k + 3, cy - k + 3, 2 * k - 6, 2 * k - 6, k - 3), INK, o)
    if live then
        add_hit(sx - 12, cy - 13, sw + 24, 26, { id = "speed", stay = true, drag = function(mx)
            r.set(0.5 + 1.5 * math.max(0, math.min(1, (mx - sx) / sw)))
        end })
        v.wheel = { y = y, h = 84, x = x, w = w, turn = function(by) r.set(mp.get_property_number("speed", 1) + by * 0.05) end }
    end
    -- The speed stands once, under the knob: one of these, or a number of its
    -- own between them, and those it would touch make room.
    local own = speed_text(r.value)
    for _, s in ipairs(SPEEDS) do if math.abs(r.value - s) < 0.005 then own = nil end end
    if own then write(pos, y + 66, 5, 12, 600, WHITE, o, own) end
    for i, s in ipairs(SPEEDS) do
        local cx, on = at(s), math.abs(r.value - s) < 0.005
        local gone = own and math.abs(at(r.value) - cx) < (measure(own, 12, 600) + measure(speed_text(s), 12, 500)) / 2 + 6
        local o = o * glide(v.move, "speed/room" .. i, gone and 0 or 1, 0.12)
        local lit = glide(v.move, "speed/" .. i, (on or live and over(cx - 19, y + 54, 38, 26)) and 1 or 0, 0.16)
        write(cx, y + 66, 5, 12, on and 600 or 500, WHITE, (0.6 + 0.4 * lit) * o, speed_text(s))
        if live and not gone then add_hit(cx - 19, y + 54, 38, 26, { id = "speed/" .. i, stay = true, run = function() r.set(s, true) end }) end
    end
end

local function draw_head(r, x, y, w, o)
    local h, tx = r.h - 19, x + 5
    if type(r.still) == "string" then
        local sy = y + 4 + (h - STILL_H) / 2
        fill(rr(x + 11, sy + 12, STILL_W - 12, STILL_H - 12, 5), BLACK, 0.7 * o, string.format("\\blur%.1f", 4 * host.scale()))
        still(r.still, x + 5, sy, -100, RES_Y + 100, o)
        tx = tx + STILL_W + 11
    end
    local top = y + 4 + (h - 16 - 18 * #r.lines) / 2
    write(tx, top + 6.5, 4, 11, 650, mix(WHITE, accent(), 0.85), o, fit(tostring(r.over or ""):upper(), 11.9, 600, r.room), "\\fsp0.88")
    for i, line in ipairs(r.lines) do write(tx, top + 7 + 18 * i, 4, 15, 650, INK, o, line) end
    fill(rr(x, y + r.h - 6, w, 1, 0), WHITE, 0.08 * o)
end

local function draw_line(v, r, i, x, y, w, o, hot)
    -- .mi and #ddm button: icon, name, what it's set to, key or tick.
    local lit = glide(v.move, "lit" .. i, (hot or r.open) and 1 or 0, 0.12)
    local left, right = x + (r.icon and 9 or 10), x + w - 9
    local mid = y + 17
    if r.icon then
        local plain = mix(INK, WHITE, lit)
        icon(r.icon, left + (r.first and lit or 0), mid - 8, r.first and mix(accent(), WHITE, 0.2 * lit) or plain, (r.first and 1 or 0.66 + 0.34 * lit) * o)
        left = left + 25
    end
    if r.tick then
        -- Drawn as it is picked, undrawn as another one is.
        tick(right - 15, mid - 8, mix(accent(), WHITE, 0.28), o, glide(v.move, "tick" .. r.id, r.on and 1 or 0, r.on and 0.17 or 0.14))
        right = right - 15 - 8
    end
    if r.sub or r.chevron then
        icon("chevron", right - 13 + lit, mid - 8, INK, (0.5 + 0.25 * lit) * o)
        right = right - 16
    end
    if r.key then
        write(right, mid, 6, 12, 500, INK, (0.6 + 0.15 * lit) * o, r.key)
        right = right - measure(r.key, 12, 500) - 9
    elseif r.note then
        write(right, mid, 6, 11.5, 500, INK, (r.on and 0.72 or 0.5) * o, r.note)
        right = right - measure(r.note, 11.5, 500) - 9
    end
    local weight = r.first and 600 or 500
    local name = fit(r.label, 13.5, weight, right - left)
    write(left, mid, 4, 13.5, weight, (r.first or r.on) and WHITE or mix(r.tick and "D9DCDC" or ROW, WHITE, lit), o, name)
    left = left + measure(name, 13.5, weight)
    if r.more then write(left + 6, mid, 4, 12, 500, INK, 0.62 * o, fit(r.more, 12, 500, right - left - 6)) end
    if r.value and right - left > 40 then write(right - 3, mid, 6, 12, 500, INK, 0.62 * o, fit(r.value, 12, 500, right - left - 12)) end
end

local function draw_episode(v, r, i, x, y, w, o, hot, top, bottom)
    local lit = glide(v.move, "lit" .. i, hot and 1 or 0, 0.12)
    local mid, left, right = y + r.h / 2, x + 10, x + w - 9
    if r.pictures then
        still(r.still, x + 5, mid - STILL_H / 2, top, bottom, o)
        left = x + 5 + STILL_W + 10
    end
    if r.number then
        local wide = math.max(22, measure("0", 19, 600) * #r.number * 0.72)
        write(left + wide / 2, mid - 0.5, 5, 19, "Barlow Condensed", r.on and accent() or MUTE, o, r.number, "\\b1")
        left = left + wide + 9
    elseif r.titles then
        left = left + 31 -- in line with the titles above
    end
    if r.watched then
        tick(right - 15, mid - 8, MUTE, o, 1)
        right = right - 15 - 8
    end
    if r.note then
        write(right, mid, 6, 11.5, 500, INK, 0.5 * o, r.note)
        right = right - measure(r.note, 11.5, 500) - 9
    end
    write(left, mid, 4, 13.5, r.on and 600 or 500, r.on and WHITE or mix(r.watched and MUTE or ROW, WHITE, lit * (r.watched and 0.6 or 1)), o,
        fit(r.label, 13.5, r.on and 600 or 500, right - left))
end

local function draw_view(card, v, x, y, w, live, fade)
    -- The rows, in a window v.view_h high that scrolls.
    local top, bottom = y, y + v.view_h
    local most = limit(v)
    v.scroll = math.max(0, math.min(most, v.scroll))
    local at = glide(v.move, "scroll", v.scroll, v.dragging and 0 or 0.22)
    if S == 1 then at = snap(at) end
    local scrolls = most > 0.5
    local inner = scrolls and w - 6 or w
    local clip = CLIP
    if scrolls then CLIP = string.format("\\clip(%d,%d,%d,%d)", card.clip[1], math.max(card.clip[2], math.floor(top)), card.clip[3], math.min(card.clip[4], math.ceil(bottom))) end

    -- Which row is lit: the one under the mouse, or the keyboard's.
    local hot
    if live then
        if card.kbd then hot = v.focus
        elseif held and held.row and held.view == v then hot = held.row
        elseif over(x, top, w, v.view_h) then
            local my = host.mouse().y - top + at
            for i, r in ipairs(v.rows) do
                if my >= r.y and my < r.y + r.h + GAP and (r.run or r.sub or r.switch) then hot = i end
            end
        end
    end
    v.hot = hot
    local mark = hot or (card.fly_row and card.view == v and card.fly_row)
    if mark and v.rows[mark] then
        local r = v.rows[mark]
        if not v.lit then v.move.hy, v.move.hh = nil, nil end -- it was gone: it starts right there
        v.lit = r
    else
        v.lit = nil
    end
    local seen = glide(v.move, "hl", v.lit and 1 or 0, 0.11)
    if v.lit then v.last = v.lit end
    if seen > 0.01 and v.last then
        local r, down = v.last, held and held.row and held.view == v
        local hy, hh = glide(v.move, "hy", r.y, 0.15), glide(v.move, "hh", r.h, 0.15)
        local press = glide(v.move, "press", down and 1 or 0, 0.07)
        local dx, dy = inner * 0.007 * press, hh * 0.007 * press
        fill(rr(x + dx, y + hy - at + dy, inner - 2 * dx, hh - 2 * dy, 8), WHITE, (0.1 + 0.06 * press) * seen * fade)
    end

    for i, r in ipairs(v.rows) do
        local ry = y + r.y - at
        if ry + r.h > top and ry < bottom then
            local o = fade * since(v.born, 0.01 * math.min(i, 14) + (v.wait or 0), 0.15)
            if scrolls then
                -- The list fades out where it goes on (mask-image in the app).
                local mid = ry + r.h / 2
                o = o * math.min(1, math.max(0, 1 - math.min(1, (most - at) / 20) * (1 - (bottom - mid) / 44)))
                    * math.min(1, math.max(0, 1 - math.min(1, at / 20) * (1 - (mid - top) / 36)))
            end
            local clear = live and hits
            local s0, x0, y0 = S, OX, OY
            local press = held and held.row == i and held.view == v
            local small = 1 - 0.018 * glide(v.move, "small" .. i, press and 1 or 0, 0.08)
            if small < 1 and S == 1 and not (r.episode and r.pictures) then S, OX, OY = small, x + inner / 2, ry + r.h / 2 end
            local whole = clear and { row = i, view = v, card = card, stay = r.stay, run = r.run, sub = r.sub, id = r.switch and r.id or nil } or nil
            local hy1, hy2 = math.max(ry, top), math.min(ry + r.h + GAP, bottom)
            if r.sep then
                fill(rr(x + 8, ry + 4, inner - 16, 1, 0), WHITE, 0.08 * o)
            elseif r.head then
                draw_head(r, x, ry, inner, o)
            elseif r.text then
                write(x + 10, ry + 17, 4, 13.5, 500, INK, 0.62 * o, r.text)
            elseif r.seg then
                if r.title then
                    write(x + 10, ry + 15, 4, 11, 600, INK, 0.58 * o, r.title:upper(), "\\fsp0.66")
                    if r.note then write(x + inner - 10, ry + 15, 6, 11.5, 500, INK, 0.72 * o, r.note) end
                end
                draw_seg(v, r, x + 4, ry + (r.title and 26 or 4), inner - 8, clear, o, r.id)
            elseif r.speed then
                draw_speed(v, r, x + 4, ry, inner - 8, clear, o)
            elseif r.step then
                write(x + 10, ry + 18, 4, 13.5, 500, INK, o, r.label)
                draw_step(v, r, x, ry, inner, clear, o)
            elseif r.switch then
                if whole then add_hit(x, hy1, inner, hy2 - hy1, whole) end
                write(x + 10, ry + 18, 4, 13.5, 500, INK, o, r.label)
                draw_switch(v, r, x + inner - 8 - 38, ry + 7, o)
            elseif r.episode then
                if whole then add_hit(x, hy1, inner, hy2 - hy1, whole) end
                draw_episode(v, r, i, x, ry, inner, o, hot == i, top, bottom)
            else
                if whole then add_hit(x, hy1, inner, hy2 - hy1, whole) end
                r.open = card.fly_row == i and card.view == v
                draw_line(v, r, i, x, ry, inner, o, hot == i)
            end
            S, OX, OY = s0, x0, y0
        end
    end
    CLIP = clip

    if scrolls then
        local th = math.max(28, v.view_h * v.view_h / v.height)
        local ty = top + (v.view_h - th) * at / most
        local hot_bar = live and (v.dragging or over(x + w - 9, top, 14, v.view_h))
        fill(rr(x + w - 4, ty, 4, th, 2), WHITE, (0.22 + 0.14 * glide(v.move, "bar", hot_bar and 1 or 0, 0.12)) * fade)
        if live then
            add_hit(x + w - 9, top, 14, v.view_h, { id = "bar", stay = true, drag = function(_, my)
                if not v.dragging then v.dragging = (my >= ty and my <= ty + th) and my - ty or th / 2 end
                v.scroll = (my - v.dragging - top) / math.max(1, v.view_h - th) * most
            end, drop = function() v.dragging = nil end })
        end
    end
end

local function surface(x, y, w, h, r, tint)
    -- The card itself: shadow, glass colour, the show's glow, a fine edge.
    local path = rr(x, y, w, h, r)
    fill(rr(x + 14, y + 36, w - 28, h - 28, math.min(r, 10)), BLACK, 0.8, "\\blur30\\iclip(" .. path .. ")")
    fill(path, SURFACE, tint)
    -- radial-gradient(120% 60% at 15% 0%, accent 20%, transparent 70%)
    local gw, gh = w * 1.2 * 0.7, h * 0.6 * 0.7
    for i = 1, 6 do
        local k = i / 6
        local a, b = gw * k, gh * k
        local l, t, R, B = px(x + w * 0.15 - a), py(y - b), px(x + w * 0.15 + a), py(y + b)
        local cx, cy, kx, ky = (l + R) / 2, (t + B) / 2, (R - l) / 2 * 0.5523, (B - t) / 2 * 0.5523
        fill(string.format("m %.1f %.1f b %.1f %.1f %.1f %.1f %.1f %.1f b %.1f %.1f %.1f %.1f %.1f %.1f b %.1f %.1f %.1f %.1f %.1f %.1f b %.1f %.1f %.1f %.1f %.1f %.1f",
            cx, t, cx + kx, t, R, cy - ky, R, cy, R, cy + ky, cx + kx, B, cx, B, cx - kx, B, l, cy + ky, l, cy, l, cy - ky, cx - kx, t, cx, t),
            accent(), 0.2 / 6, "\\blur" .. math.floor(math.min(12, gh / 8)) .. "\\clip(" .. path .. ")")
    end
    fill(ring(x, y, w, h, r, 1), WHITE, 0.15)
    -- inset 0 1px 0 rgba(255,255,255,.18): a lighter top edge
    fill(path .. rr(x, y + 1, w, h, r, true), WHITE, 0.12, string.format("\\clip(%d,%d,%d,%d)", math.floor(px(x)) - 1, math.floor(py(y)) - 1, math.ceil(px(x + w)) + 1, math.floor(py(y + math.min(h / 2, 14)))))
end

local function draw_card(card)
    local x, y, w, h = place(card)
    local live = not card.leaving
    local o, r, solid = 1, RADIUS, false
    S, DY, OX, OY = 1, 0, 0, 0
    if card.kind == "context" or card.kind == "fly" then
        -- cmIn / cmOut: out of the corner it was opened from.
        local k
        if live then
            k = since(card.born, 0, 0.155)
            S, o = 0.945 + 0.055 * k, k
        else
            k = 1 - since(card.leaving, 0, 0.12, LEAVE)
            S, o = 0.97 + 0.03 * k, k * card.leave_from
        end
        if live then card.shown = o end
        DY = -4 * (1 - k) * (card.up and -1 or 1)
        OX = (card.side or card.left) and x + w or x
        OY = card.kind == "fly" and card.parent.box[2] + PAD + card.parent.view.rows[card.row_at].y + 17 or card.up and y + h or y
        solid = k < 1
        if k >= 1 then S, DY = 1, 0 end
    else
        -- One shape: it grows out of the button, runs to the next button's
        -- place, and goes back into its own.
        local cx = host.anchor(card.kind) or host.anchor("tune") or x + w / 2
        local size = 44 / Z -- the button's own
        local bx, by = cx - size / 2, host.button_y() - size / 2
        local dur = card.dur or 0.2
        if not live then x, y, w, h = bx, by, size, size end
        local fresh = not card.box
        local set, ease = card.move, card.ease or OUT
        x = glide(set, "x", x, dur, ease, fresh and bx or nil)
        y = glide(set, "y", y, dur, ease, fresh and by or nil)
        w = glide(set, "w", w, dur, ease, fresh and size or nil)
        h = glide(set, "h", h, dur, ease, fresh and size or nil)
        r = glide(set, "r", live and RADIUS or size / 2, dur, ease, fresh and size / 2 or nil)
        solid = math.max(math.abs(set.x.to - x), math.abs(set.y.to - y), math.abs(set.w.to - w), math.abs(set.h.to - h)) > 0.4
        o = live and since(card.born, 0, 0.1) or 1 - since(card.leaving, 0.1, 0.12, LEAVE)
        if not solid then x, y, w, h, card.dur, card.ease = set.x.to, set.y.to, set.w.to, set.h.to, nil, nil end
    end
    card.box = { x, y, w, h }
    card.glass = live and not solid and glass_ok()
    if not card.glass then card.has_glass = false end
    A = o
    surface(x, y, w, h, r, glide(card.move, "tint", card.has_glass and GLASS or SOLID, card.has_glass and 0.16 or 0))
    card.clip = { math.floor(px(x)), math.floor(py(y)), math.ceil(px(x + w)), math.ceil(py(y + h)) }
    CLIP = solid and string.format("\\clip(%d,%d,%d,%d)", unpack(card.clip)) or ""
    local fade = live and 1 or 1 - since(card.leaving, 0, 0.1)
    if card.kind == "context" or card.kind == "fly" then fade = 1 end
    local cw = width_of(card) - 2 * PAD
    local bottom = y + h - PAD
    if tabs_of(card) then
        -- Under the list: the card grows upwards, so here they never move.
        local tabs = { seg = {} }
        for i, t in ipairs({ { "episodes", "Episodes" }, { "chapters", "Chapters" } }) do
            tabs.seg[i] = { text = t[2], on = card.view.kind == t[1], run = function() M.tab(t[1]) end }
        end
        draw_seg(card, tabs, x + PAD, bottom - 38, cw, live, fade * since(card.born, 0.05, 0.15), "tabs")
    end
    if card.ghost then
        local g = card.ghost
        local k = 1 - since(g.gone, 0, 0.1)
        if k > 0 then draw_view(card, g, x + PAD, y + PAD, g.width, false, k * fade) else card.ghost = nil end
    end
    card.view.width = cw
    draw_view(card, card.view, x + PAD, y + PAD, cw, live, fade)
    A, S, DY, CLIP = 1, 1, 0, ""
end

local function refresh(card)
    -- What mpv says now, in the same rows.
    local v = card.view
    v.rows = CONTENT[v.kind]()
end

local busy = false
draw = function(steady)
    if busy or #cards == 0 then return end
    busy = true
    now, moving, last_draw = mp.get_time(), false, mp.get_time()
    fit_size()
    ev, hits, stills.now = {}, {}, {}
    for i = #cards, 1, -1 do
        local c = cards[i]
        if c.leaving and now - c.leaving > 0.225 then table.remove(cards, i)
        elseif c.leaving then moving = true end
    end
    if not steady then for _, c in ipairs(cards) do if not c.leaving then refresh(c) end end end
    for _, c in ipairs(cards) do
        c.view.wheel = nil
        if c.kind ~= "fly" then draw_card(c) end
    end
    for _, c in ipairs(cards) do if c.kind == "fly" then draw_card(c) end end
    -- Glass for the cards that have arrived, the menu first.
    local a, b = main and main.glass and main or nil, fly and fly.glass and fly or nil
    if not a then b = nil end
    set_glass(a and a.box, b and b.box)
    for _, c in ipairs(cards) do
        local has = c == a or c == b
        if c.has_glass ~= has then c.has_glass, moving = has, true end
    end
    layer.res_x, layer.res_y, layer.data = host.width(), RES_Y, table.concat(ev, "\n")
    if #cards == 0 then layer:remove() else layer:update() end
    show_stills()
    make_stills()
    busy = false
    if moving and not timer then
        timer = mp.add_timeout(FRAME, function()
            timer = nil
            draw(true)
        end)
    end
end

-- Opening and closing -----------------------------------------------------

local BUTTONS = { "list", "subs", "audio", "tune" }
local waiting                                -- the submenu's timer for following the mouse

local function changed()
    draw()
    host.changed()
end

local function leave(card)
    if card and not card.leaving then
        card.leaving, card.leave_from = mp.get_time(), card.shown or 1
        card.fly_row, card.has_glass = nil, false
    end
end

local function let_go()
    -- Whatever the mouse held down, a repeating step first of all.
    local h = held
    held = nil
    if not h then return false end
    if h.timer then h.timer:kill() end
    if h.drop then h.drop() end
    return true
end

local function close_fly()
    if waiting then waiting:kill() end
    waiting = nil
    if main then main.fly_row, main.in_fly = nil, nil end
    leave(fly)
    fly = nil
end

close = function()
    if not main then return end
    now = mp.get_time()
    close_fly()
    leave(main)
    main = nil
    let_go()
    changed()
end

local function start_view(card)
    -- Lists open on what's playing, in the middle.
    local v = card.view
    place(card)
    if card.kind == "list" then
        for i, r in ipairs(v.rows) do
            if r.on then v.scroll = math.max(0, math.min(limit(v), r.y + r.h / 2 - v.view_h / 2)) v.start = i end
        end
    end
end

open_button = function(kind, tab)
    now = mp.get_time()
    local view = kind == "list" and (tab or (has_episodes() and "episodes" or "chapters")) or kind
    if main and main.kind ~= "context" then
        -- Another button: the open card runs over to it.
        local old = main.view
        old.gone, old.width = now, old.width or WIDTH - 2 * PAD
        main.ghost, main.kind, main.view = old, kind, new_view(view)
        main.view.wait = 0.03
        main.dur, main.ease, main.has_glass = 0.26, SHEET, false
        main.kbd = false
    else
        if main then
            close_fly()
            leave(main)
        end
        main = { kind = kind, born = now, move = {}, view = new_view(view), dur = 0.3, ease = SHEET }
        main.view.wait = 0.04
        cards[#cards + 1] = main
    end
    let_go()
    start_view(main)
    changed()
end

function M.open() return main ~= nil end
function M.id() return main and main.view end

function M.lit(kind)
    -- Is this button's menu the open one? (The tune button stands in for the
    -- ones a narrow window has no room for.)
    if not main or main.kind == "context" then return false end
    return main.kind == kind or kind == "tune" and not host.anchor(main.kind)
end

function M.close() close() end

function M.toggle(kind, tab)
    if main and main.kind == kind and not (tab and main.view.kind ~= tab) then close() else open_button(kind, tab) end
end

function M.tab(tab)
    if not main or main.kind ~= "list" or main.view.kind == tab then return end
    now = mp.get_time()
    local old, kbd = main.view, main.kbd
    old.gone = now
    main.ghost, main.view = old, new_view(tab)
    main.dur, main.ease, main.has_glass = 0.26, SHEET, false
    start_view(main)
    main.kbd = kbd
    if kbd then main.view.focus = main.view.start or 1 end
    draw()
end

function M.context(at)
    -- "mouse": where the mouse is; from a key: mid-picture, ready for arrows.
    if main then return close() end
    fit_size()
    now = mp.get_time()
    local m = host.mouse()
    main = { kind = "context", born = now, move = {}, view = new_view("context") }
    if at == "mouse" then
        main.x, main.y = m.x, m.y
    else
        lay_out(main.view, WIDTH)
        main.x, main.y = host.width() / 2 - WIDTH / 2, RES_Y / 2 - main.view.height / 2 - PAD
        main.kbd = true
        for i, r in ipairs(main.view.rows) do if can_focus(r) then main.view.focus = i break end end
    end
    cards[#cards + 1] = main
    changed()
end

local function open_fly(i, kbd)
    local r = main.view.rows[i]
    if not r or not r.sub or main.fly_row == i then
        if kbd and fly then fly.kbd, main.in_fly = true, true end
        return
    end
    close_fly()
    now = mp.get_time()
    fly = { kind = "fly", born = now, move = {}, view = new_view(r.sub), parent = main, row_at = i, kbd = kbd }
    main.fly_row, main.in_fly = i, kbd
    cards[#cards + 1] = fly
    if kbd then
        for n, x in ipairs(fly.view.rows) do if x.on and x.tick then fly.view.focus = n end end
        if not fly.view.focus then for n, x in ipairs(fly.view.rows) do if can_focus(x) then fly.view.focus = n break end end end
    end
end

-- The mouse ---------------------------------------------------------------

local function in_card(card, m)
    local b = card and card.box
    return b and m.x >= b[1] and m.x <= b[1] + b[3] and m.y >= b[2] and m.y <= b[2] + b[4]
end

local function follow()
    -- The right-click card's submenus open under the mouse. On the way over
    -- to an open one the mouse may cross other rows: those wait until it
    -- stops heading there.
    if not main or main.kind ~= "context" or main.kbd then return end
    local m = host.mouse()
    local function stay()
        if waiting then waiting:kill() end
        waiting = nil
    end
    if m.hover == false or fly and in_card(fly, m) then return stay() end
    if not in_card(main, m) then return end
    local at
    for i, r in ipairs(main.view.rows) do
        local y = main.box[2] + PAD + r.y
        if m.y >= y and m.y < y + r.h + GAP and can_focus(r) then at = i end
    end
    if not at or at == main.fly_row then return stay() end
    local function go()
        stay()
        if main.view.rows[at].sub then open_fly(at) else close_fly() end
    end
    if not fly then return go() end
    local dx = m.x - (main.last_x or m.x)
    if fly.left then dx = -dx end
    if dx <= 0.5 then return go() end
    if waiting then waiting:kill() end
    waiting = mp.add_timeout(0.1, function()
        waiting = nil
        if main and fly and main.view.rows[at] then
            go()
            draw()
        end
    end)
end

function M.move()
    -- The mouse moved.
    if #cards == 0 then return end
    local m = host.mouse()
    if main then
        if main.kbd then main.kbd = false end
        if fly then fly.kbd = false end
        main.in_fly = nil
        if held and held.drag then held.drag(m.x, m.y) end
        follow()
        if main then main.last_x = m.x end
    end
    if mp.get_time() - last_draw >= FRAME then draw()
    elseif not timer then
        timer = mp.add_timeout(FRAME, function()
            timer = nil
            draw()
        end)
    end
end

function M.press()
    -- True when the click was for a menu.
    if not main then return false end
    local m = host.mouse()
    if not in_card(main, m) and not in_card(fly, m) then return false end
    -- A card on its way out of its button is over it for a moment: the
    -- button still gets the click.
    if main.kind ~= "context" and m.y > host.bottom() then return false end
    for i = #hits, 1, -1 do
        local h = hits[i]
        if m.x >= h.x and m.x < h.x + h.w and m.y >= h.y and m.y < h.y + h.h and not h.wheel then
            held = h
            if h.drag then
                h.drag(m.x, m.y)
            elseif h.sub then
                open_fly(h.row)
            elseif h.run then
                local was = main
                h.run()
                if h.again then
                    -- Held down, a step goes on by itself.
                    h.timer = mp.add_timeout(0.35, function()
                        h.timer = mp.add_periodic_timer(0.06, function()
                            h.run()
                            draw()
                        end)
                    end)
                end
                if not h.stay and main == was then return close() or true end
            end
            draw()
            return true
        end
    end
    return true
end

function M.release()
    if let_go() then draw() end
end

function M.wheel(by)
    -- True when a menu took it.
    if not main then return false end
    local m = host.mouse()
    local card = fly and in_card(fly, m) and fly or main
    local v = card.view
    local w = v.wheel
    if w and m.x >= w.x and m.x < w.x + w.w and m.y >= w.y and m.y < w.y + w.h then
        w.turn(by)
    elseif v.view_h then
        v.scroll = math.max(0, math.min(limit(v), v.scroll - by * 110))
    end
    draw()
    return true
end

-- The keyboard, while a menu is open --------------------------------------

local function holder() return main and main.in_fly and fly or main end

local function step_focus(by)
    local c = holder()
    local v = c.view
    if not c.kbd then
        -- Goes on from the row under the mouse, or from the picked one.
        c.kbd = true
        v.focus = v.hot
        if not v.focus then
            for i, r in ipairs(v.rows) do if r.on and (r.tick or r.episode) then v.focus = i break end end
            if v.focus then show_row(v, v.focus) return end
        end
    end
    local i = v.focus or (by > 0 and 0 or #v.rows + 1)
    repeat i = i + by until i < 1 or i > #v.rows or can_focus(v.rows[i])
    if i >= 1 and i <= #v.rows then v.focus = i end
    if v.focus then show_row(v, v.focus) end
end

local function next_menu(by)
    if main.kind == "context" then return end
    if main.kind == "list" and tabs_of(main) then
        return M.tab(main.view.kind == "episodes" and "chapters" or "episodes")
    end
    local at = 1
    for i, k in ipairs(BUTTONS) do if k == main.kind then at = i end end
    for _ = 1, #BUTTONS do
        at = (at - 1 + by) % #BUTTONS + 1
        local k = BUTTONS[at]
        if k ~= "list" and host.anchor(k) then
            if k ~= main.kind then open_button(k) end
            return
        end
    end
end

local function sideways(by)
    local c = holder()
    local r = c.kbd and c.view.focus and c.view.rows[c.view.focus]
    if r and r.seg then
        for i, p in ipairs(r.seg) do
            if p.on then
                if r.seg[i + by] then r.seg[i + by].run() end
                return
            end
        end
        return r.seg[1].run()
    elseif r and r.switch then
        if r.on ~= (by > 0) then r.run() end
    elseif r and (r.step or r.speed) then
        r.set(r.value + by * 0.05)
    elseif main.kind == "context" then
        if by > 0 and r and r.sub then open_fly(c.view.focus, true)
        elseif by < 0 and main.in_fly then close_fly() end
    else
        next_menu(by)
    end
end

local KEY = {
    UP = function() step_focus(-1) end,
    DOWN = function() step_focus(1) end,
    LEFT = function() sideways(-1) end,
    RIGHT = function() sideways(1) end,
    TAB = function() next_menu(1) end,
    ENTER = function()
        local c = holder()
        local r = c.kbd and c.view.focus and c.view.rows[c.view.focus]
        if not r then return end
        if r.sub then return open_fly(c.view.focus, true) end
        if r.run then
            local was = main
            r.run()
            if main == was and not r.stay then close() end
        end
    end,
    ESC = function() if main.in_fly then close_fly() else close() end end,
}
M.KEYS = { "UP", "DOWN", "LEFT", "RIGHT", "TAB", "ENTER", "ESC" }

function M.key(name)
    if not main or not KEY[name] then return end
    KEY[name]()
    draw()
end

-- What mpv and the hub say ------------------------------------------------

function M.draw() if #cards > 0 then draw() end end

function M.reset()
    -- A new file: nothing of the last one stays.
    let_go()
    close_fly()
    main, cards = nil, {}
    state.want, state.paused, state.easy = nil, nil, nil
    layer:remove()
    set_glass(nil)
    stills.now = {}
    show_stills()
end

for _, name in ipairs({ "track-list", "chapter-list", "chapter", "speed", "sub-delay", "audio-delay", "sid", "panscan",
    "video-aspect-override", "pause" }) do
    mp.observe_property(name, "native", function() M.draw() end)
end

mp.register_script_message("anime-hub-info", function(raw)
    local data = utils.parse_json(raw or "")
    if type(data) == "table" and type(data.sleep) == "table" and type(data.sleep.left) == "number" then
        state.sleep, state.sleep_end = data.sleep.minutes, mp.get_time() + data.sleep.left
    end
    M.draw()
end)

mp.observe_property("user-data/anime-hub/sharp-now", "native", function() M.draw() end)

mp.register_script_message("anime-hub-switch", function(raw)
    local data = utils.parse_json(raw or "")
    if type(data) == "table" and data.state ~= "loading" then
        state.want = nil
        if state.paused then  -- no switch after all: carry on
            state.paused = nil
            mp.set_property_native("pause", false)
        end
        M.draw()
    end
end)

mp.register_script_message("anime-hub-easyread", function(raw)
    local data = utils.parse_json(raw or "")
    if type(data) == "table" then
        state.easy = { on = data.on == true, anchors = data.anchors or (state.easy and state.easy.anchors) or "bigger" }
        M.draw()
    end
end)

mp.register_event("shutdown", function()
    for file in pairs(stills.files) do os.remove(file) end
end)

function M.easy() return state.easy end

return M
end
