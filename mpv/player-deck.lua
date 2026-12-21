-- Anime Hub: the "Deck" player look, Decision 54. The app's own look in mpv:
-- one slim dark glass row slides up from the bottom, pills everywhere, white for
-- the main action, one soft highlight for "selected", and the keys shown in
-- the app's little badges. The one-row dock, tabbed panels and right-click menu
-- came from Elias's VLC Figma design as layout ideas, not as a style.
-- Nothing is shared with the Soft look: a look is a whole script (Decision 52).
local utils = require "mp.utils"

local H = 720
local DOCK = 44                      -- the dock's height
local NARROW, SEEK_ROW = 1000, 28    -- below NARROW wide, the seek bar gets its own row
local MIN_TRACK = 160                -- the seek bar's least width before labels give way
local PANEL_GAP = 12
local GLASS, GLASS_A = "120F0E", 0x48     -- BGR, like all colours here; the app's --glass-h
local POP, POP_A = "1B1716", 0x14         -- the app's --glass-pop
local PICK_A = 0xDB                       -- white at 14 %, the app's --pick
local WHITE, SOFTTEXT, DIM, INK = "F1F3F3", "C6C9C9", "928C8C", "111111"
local UI, TITLE, MONO, HIDE_AFTER = "Hanken Grotesk", "Barlow Condensed", "JetBrains Mono", 2.5
local EDGE = "\\bord1\\3c&HFFFFFF&\\3a&HE6&"

local st = {
    w = 1280, scale = 1, mouse = { x = 0, y = 0, hover = false }, raw_mouse = nil,
    mouse_active = false, had_hover = false, seen = false,
    slide = 0, want = false,               -- 0 hidden, 1 fully up
    glide = { x = 0, a = 0, target = nil },-- the moving highlight
    hits = {}, menu = nil, drag = nil, remaining = false,
}
local info, parts = {}, {}
local thumb
local hub_thumb
local screen = mp.create_osd_overlay("ass-events")

-- Colours ---------------------------------------------------------------

local function bgr(hex)
    local r, g, b = tostring(hex):match("#(%x%x)(%x%x)(%x%x)")
    return r and (b .. g .. r):upper() or "6FA4F2"
end

local function accent() return bgr(info.accent or "#f2a46f") end

local function blend(a, b, t)
    local out = ""
    for i = 1, 5, 2 do
        local x, y = tonumber(a:sub(i, i + 1), 16), tonumber(b:sub(i, i + 1), 16)
        out = out .. string.format("%02X", math.floor(x + (y - x) * t + 0.5))
    end
    return out
end

-- Shapes, as point lists: clockwise is solid, reversed cuts a hole ----------

local function arc(cx, cy, r, from, to, out, steps)
    for i = 0, steps do
        local t = math.rad(from + (to - from) * i / steps)
        out[#out + 1] = cx + r * math.cos(t)
        out[#out + 1] = cy + r * math.sin(t)
    end
    return out
end

local function path(points, reversed)
    local out, n = {}, #points / 2
    for i = 1, n do
        local k = reversed and n - i + 1 or i
        out[#out + 1] = string.format("%s %.2f %.2f", i == 1 and "m" or "l", points[k * 2 - 1], points[k * 2])
    end
    return table.concat(out, " ") .. " "
end

local function snap(v)
    -- Onto the screen's own pixels: an edge between two pixels looks soft.
    return math.floor(v * st.scale + 0.5) / st.scale
end

local function round_box(x, y, w, h, r, reversed)
    -- Real curves: a corner made of short lines shows its facets at 1440p.
    local l, t, R, b = snap(x), snap(y), snap(x + w), snap(y + h)
    r = math.min(r, (R - l) / 2, (b - t) / 2)
    local c = r * 0.4477
    local f = function(...) return string.format(...) end
    if r <= 0 then
        return reversed and f("m %.2f %.2f l %.2f %.2f l %.2f %.2f l %.2f %.2f ", l, t, l, b, R, b, R, t)
            or f("m %.2f %.2f l %.2f %.2f l %.2f %.2f l %.2f %.2f ", l, t, R, t, R, b, l, b)
    end
    if reversed then
        return f("m %.2f %.2f b %.2f %.2f %.2f %.2f %.2f %.2f l %.2f %.2f b %.2f %.2f %.2f %.2f %.2f %.2f "
            .. "l %.2f %.2f b %.2f %.2f %.2f %.2f %.2f %.2f l %.2f %.2f b %.2f %.2f %.2f %.2f %.2f %.2f ",
            l + r, t, l + c, t, l, t + c, l, t + r, l, b - r, l, b - c, l + c, b, l + r, b,
            R - r, b, R - c, b, R, b - c, R, b - r, R, t + r, R, t + c, R - c, t, R - r, t)
    end
    return f("m %.2f %.2f l %.2f %.2f b %.2f %.2f %.2f %.2f %.2f %.2f l %.2f %.2f b %.2f %.2f %.2f %.2f %.2f %.2f "
        .. "l %.2f %.2f b %.2f %.2f %.2f %.2f %.2f %.2f l %.2f %.2f b %.2f %.2f %.2f %.2f %.2f %.2f ",
        l + r, t, R - r, t, R - c, t, R, t + c, R, t + r, R, b - r, R, b - c, R - c, b, R - r, b,
        l + r, b, l + c, b, l, b - c, l, b - r, l, t + r, l, t + c, l + c, t, l + r, t)
end

local function box(x, y, w, h, r) return round_box(x, y, w, h, r) end
local function hole(x, y, w, h, r) return round_box(x, y, w, h, r, true) end

local K = 1   -- icon units to screen units, while an icon is being built

local function along(v, width)
    -- A straight stroke's centre, so both its edges land on whole pixels.
    local dev = v * st.scale
    if math.floor(width * st.scale + 0.5) % 2 == 0 then return math.floor(dev + 0.5) / st.scale end
    return (math.floor(dev) + 0.5) / st.scale
end

local function pen(width, ...)
    -- Round strokes through the given x, y pairs.
    local pts, out = { ... }, {}
    local w = math.max(1, math.floor(width * K * st.scale + 0.5)) / st.scale
    local r = w / 2
    for i = 1, #pts - 3, 2 do
        local x1, y1, x2, y2 = pts[i] * K, pts[i + 1] * K, pts[i + 2] * K, pts[i + 3] * K
        if x1 == x2 then
            x1 = along(x1, w)
            x2 = x1
        elseif y1 == y2 then
            y1 = along(y1, w)
            y2 = y1
        end
        local th = math.deg(math.atan2(y2 - y1, x2 - x1))
        local p = {}
        arc(x2, y2, r, th - 90, th + 90, p, 10)
        arc(x1, y1, r, th + 90, th + 270, p, 10)
        out[#out + 1] = path(p)
    end
    return table.concat(out)
end

local function curve(width, cx, cy, radius, from, to)
    -- One smooth bent stroke with round ends, not many short ones.
    local w = math.max(1, math.floor(width * K * st.scale + 0.5)) / st.scale
    local r, R, p = w / 2, radius * K, {}
    cx, cy = cx * K, cy * K
    arc(cx, cy, R + r, from, to, p, 24)
    arc(cx + R * math.cos(math.rad(to)), cy + R * math.sin(math.rad(to)), r, to, to + 180, p, 10)
    arc(cx, cy, R - r, to, from, p, 24)
    arc(cx + R * math.cos(math.rad(from)), cy + R * math.sin(math.rad(from)), r, from + 180, from + 360, p, 10)
    return path(p)
end

local function blob(points, r)
    -- A filled shape with very round corners.
    local n, p = #points / 2, {}
    if K ~= 1 then
        local scaled = {}
        for i, v in ipairs(points) do scaled[i] = v * K end
        points, r = scaled, r * K
    end
    for i = 1, n do
        local a = (i - 2) % n
        local c = (i - 1) % n
        local b = i % n
        local ax, ay = points[a * 2 + 1], points[a * 2 + 2]
        local x, y = points[c * 2 + 1], points[c * 2 + 2]
        local bx, by = points[b * 2 + 1], points[b * 2 + 2]
        local la, lb = math.sqrt((ax - x) ^ 2 + (ay - y) ^ 2), math.sqrt((bx - x) ^ 2 + (by - y) ^ 2)
        for s = 0, 12 do
            local t = s / 12
            local px = (1 - t) ^ 2 * (x + (ax - x) * r / la) + 2 * t * (1 - t) * x + t ^ 2 * (x + (bx - x) * r / lb)
            local py = (1 - t) ^ 2 * (y + (ay - y) * r / la) + 2 * t * (1 - t) * y + t ^ 2 * (y + (by - y) * r / lb)
            p[#p + 1] = px
            p[#p + 1] = py
        end
    end
    return path(p)
end

-- Icons on a 24 box, one colour each: even outlines with round ends, nothing
-- smaller than the stroke. Built for the exact size and screen they appear on:
-- scaling a finished shape blurs its edges.
local function ibox(x, y, w, h, r) return box(x * K, y * K, w * K, h * K, r * K) end

local function ring(x, y, w, h, r, width)
    -- An outline with the same thickness on all four sides.
    local t = math.max(1, math.floor(width * K * st.scale + 0.5)) / st.scale
    local l, u = snap(x * K), snap(y * K)
    local W, Hh = snap((x + w) * K) - l, snap((y + h) * K) - u
    return box(l, u, W, Hh, r * K) .. hole(l + t, u + t, W - 2 * t, Hh - 2 * t, math.max(0, r * K - t))
end

local function speaker() return blob({ 2.5, 9.5, 6.5, 9.5, 12, 5, 12, 19, 6.5, 14.5, 2.5, 14.5 }, 1.1) end

local function corners()
    return curve(2.2, 8, 8, 4, 180, 270) .. pen(2.2, 4, 8, 4, 9.5) .. pen(2.2, 8, 4, 9.5, 4)
        .. curve(2.2, 16, 8, 4, 270, 360) .. pen(2.2, 20, 8, 20, 9.5) .. pen(2.2, 14.5, 4, 16, 4)
        .. curve(2.2, 8, 16, 4, 90, 180) .. pen(2.2, 4, 14.5, 4, 16) .. pen(2.2, 8, 20, 9.5, 20)
        .. curve(2.2, 16, 16, 4, 0, 90) .. pen(2.2, 20, 14.5, 20, 16) .. pen(2.2, 14.5, 20, 16, 20)
end

local ICON = {
    play = function() return blob({ 6, 3, 22, 12, 6, 21 }, 5) end,
    pause = function() return pen(3.2, 8.5, 5, 8.5, 19) .. pen(3.2, 15.5, 5, 15.5, 19) end,
    back = function() return pen(2.4, 11.5, 6, 5.5, 12, 11.5, 18) .. pen(2.4, 19, 6, 13, 12, 19, 18) end,
    forward = function() return pen(2.4, 12.5, 6, 18.5, 12, 12.5, 18) .. pen(2.4, 5, 6, 11, 12, 5, 18) end,
    speaker = function() return speaker() .. curve(2, 12, 12, 4.5, -38, 38) .. curve(2, 12, 12, 8.5, -38, 38) end,
    quiet = function() return speaker() .. curve(2, 12, 12, 4.5, -38, 38) end,
    muted = function() return speaker() .. pen(2, 16, 9.5, 21, 14.5) .. pen(2, 21, 9.5, 16, 14.5) end,
    subs = function()
        return ring(2, 5, 20, 14, 4.5, 2.2) .. pen(2.2, 6.5, 10.5, 12, 10.5) .. pen(2.2, 6.5, 14, 9, 14) .. pen(2.2, 13, 14, 17.5, 14)
    end,
    wave = function()
        return pen(2.2, 4, 10, 4, 14) .. pen(2.2, 8, 7, 8, 17) .. pen(2.2, 12, 4, 12, 20) .. pen(2.2, 16, 7, 16, 17) .. pen(2.2, 20, 10, 20, 14)
    end,
    tune = function()
        return pen(2.2, 3.5, 7.5, 20.5, 7.5) .. pen(2.2, 3.5, 16.5, 20.5, 16.5) .. ibox(12.5, 4, 7, 7, 3.5) .. ibox(4.5, 13, 7, 7, 3.5)
    end,
    list = function() return pen(2.2, 4, 6, 20, 6) .. pen(2.2, 4, 12, 20, 12) .. pen(2.2, 4, 18, 13, 18) end,
    full = corners,
    next = function() return pen(2.4, 6.5, 6, 12.5, 12, 6.5, 18) .. pen(2.4, 17.5, 6, 17.5, 18) end,
    film = function() return ring(2.5, 4.5, 19, 15, 4.5, 2.2) .. pen(2.2, 9, 12, 15, 12) end,
    speed = function()
        return curve(2.2, 12, 14.5, 8, 150, 390) .. pen(2.2, 12, 14.5, 16.6, 9.6) .. ibox(10.6, 13.1, 2.8, 2.8, 1.4)
    end,
    speed_arc = function()
        return curve(2.2, 12, 14.5, 8, 150, 390) .. ibox(10.4, 12.9, 3.2, 3.2, 1.6)
    end,
    chev_r = function() return pen(2.5, 9, 5.5, 15.5, 12, 9, 18.5) end,
    chev_l = function() return pen(2.5, 15, 5.5, 8.5, 12, 15, 18.5) end,
    loop = function()
        return curve(2.2, 12, 12, 7.5, 40, 320) .. pen(2.2, 18.1, 3.4, 17.75, 7.2, 14, 6.85)
    end,
    shot = function()
        return ring(3, 6.5, 18, 13, 3.8, 2.1) .. pen(2.2, 9.2, 5.2, 14.8, 5.2) .. ring(8.5, 9.5, 7, 7, 3.5, 1.9)
    end,
}

local built = {}

local function icon_shape(name, size)
    -- An even number of screen pixels: the box has a true middle.
    local pixels = math.floor(size * st.scale / 2 + 0.5) * 2
    local key = name .. "/" .. pixels .. "/" .. st.scale
    if not built[key] then
        K = pixels / st.scale / 24
        built[key] = ICON[name]()
        K = 1
    end
    return built[key]
end

-- Writing events --------------------------------------------------------

-- Narrow windows (a 4:3 or half-screen window) stack the dock in two rows:
-- the seek bar alone on top, the buttons below, so the bar stays wide.
local function narrow() return st.w < NARROW end
local function dock_h() return narrow() and DOCK + SEEK_ROW or DOCK end

local function dy() return snap((1 - st.slide) * (dock_h() + 24)) end

local function fill(ev, shape, color, a, tags)
    ev[#ev + 1] = string.format("{\\an7\\pos(0,%.2f)\\bord0\\shad0\\1c&H%s&\\1a&H%02X&%s\\p1}%s{\\p0}",
        dy(), color, a or 0, tags or "", shape)
end

local function write(ev, x, y, an, size, color, s, bold, font, a)
    ev[#ev + 1] = string.format("{\\an%d\\pos(%.1f,%.1f)\\fn%s\\fs%d\\b%d\\bord0\\shad0\\1c&H%s&\\1a&H%02X&}%s",
        an, snap(x), snap(y + dy()), font or UI, size, bold and 1 or 0, color, a or 0, s)
end

local function draw_icon(ev, name, cx, cy, color, size)
    size = size or 24
    ev[#ev + 1] = string.format("{\\an7\\pos(%.3f,%.3f)\\bord0\\shad0\\1c&H%s&\\p1}%s{\\p0}",
        snap(cx - size / 2), snap(cy - size / 2 + dy()), color, icon_shape(name, size))
end

local function badge(ev, x, y, key)
    -- The app's key badge, its right edge at x. Returns its left edge.
    local w = math.max(22, 10 + #key * 8)
    fill(ev, box(x - w, y - 11, w, 22, 7), "FFFFFF", 0xE0)
    write(ev, x - w / 2, y, 5, 13, SOFTTEXT, key, false, MONO)
    return x - w
end

local function clean(s)
    -- libass has no \\ escape: a zero-width no-break space after each
    -- backslash keeps \N, \n and \h in names literal (as mpv's osc.lua does).
    return (tostring(s or ""):gsub("\\", "\\\239\187\191"):gsub("{", "\\{"):gsub("}", "\\}"):gsub("[\r\n]+", " "))
end

local hud_mute, hud_show_msg -- defined in the hotkey HUD section below

local function trim(s, n)
    if #s <= n then return s end
    local cut = n
    while cut > 1 and s:byte(cut) >= 128 and s:byte(cut) < 192 do cut = cut - 1 end
    return s:sub(1, cut - 1) .. "…"
end

local function clock(t)
    if type(t) ~= "number" then return "--:--" end
    t = math.max(0, math.floor(t))
    local h, m, s = math.floor(t / 3600), math.floor(t / 60) % 60, t % 60
    return h > 0 and string.format("%d:%02d:%02d", h, m, s) or string.format("%02d:%02d", m, s)
end

local function inside(x, y, w, h)
    local m = st.mouse
    return m.hover ~= false and m.x >= x and m.x <= x + w and m.y >= y and m.y <= y + h
end

local function hit(x, y, w, h, fields)
    fields.x, fields.y, fields.w, fields.h = x, y, w, h
    st.hits[#st.hits + 1] = fields
end

local moving = false

local function ease(from, to, speed)
    if math.abs(to - from) < 0.5 then return to end
    moving = true
    return from + (to - from) * speed
end

local function settle(from, to, speed)
    if math.abs(to - from) < 0.01 then return to end
    moving = true
    return from + (to - from) * speed
end

-- The menus' content ------------------------------------------------------

local NAMES = { ja = "Japanese", jpn = "Japanese", en = "English", eng = "English", de = "German", ger = "German",
    deu = "German", es = "Spanish", spa = "Spanish", fr = "French", fre = "French", fra = "French", it = "Italian",
    ita = "Italian", pt = "Portuguese", por = "Portuguese", ru = "Russian", rus = "Russian", ar = "Arabic",
    ara = "Arabic", zh = "Chinese", zho = "Chinese", chi = "Chinese", ko = "Korean", kor = "Korean" }

local function open_at(kind, tab, anchor)
    local m = st.menu
    if m and m.tab == tab then
        st.menu = nil
    elseif m and m.kind == kind then
        -- Another button of the same panel: it stays where it is.
        st.menu = { kind = kind, tab = tab, top = 0, anchor = m.anchor, pill = m.pill, body = m.body }
    else
        st.menu = { kind = kind, tab = tab, top = 0, anchor = anchor }
    end
end

local function open_panel(tab, anchor) open_at("panel", tab, anchor) end
local function open_list(tab, anchor) open_at("list", tab, anchor) end

local function tracks(kind, none)
    local rows = {}
    if none then
        rows[1] = { label = none, on = not mp.get_property_native("sid"), run = function()
            if hud_mute then hud_mute("subs", 0.35) end
            mp.set_property("sid", "no")
        end, stay = true }
    end
    for _, t in ipairs(mp.get_property_native("track-list") or {}) do
        if t.type == kind then
            local lang = t.lang and NAMES[t.lang:lower()] or t.lang
            local name = lang and t.title and t.title ~= "" and (lang .. " · " .. t.title) or lang or t.title or ("Track " .. t.id)
            rows[#rows + 1] = { label = name, on = t.selected, stay = true,
                run = function()
                    if hud_mute then hud_mute(kind == "sub" and "subs" or "audio", 0.35) end
                    mp.set_property_number(kind == "sub" and "sid" or "aid", t.id)
                end }
        end
    end
    return rows
end

local function picks(title, prop, list, note)
    local current, items = mp.get_property(prop), {}
    for _, p in ipairs(list) do
        items[#items + 1] = { text = p[1], on = current == p[2] or (tonumber(current) and tonumber(current) == tonumber(p[2])),
            run = function()
                if prop == "speed" and hud_mute then hud_mute("speed", 0.35) end
                if prop == "video-aspect-override" and hud_mute then hud_mute("aspect", 0.35) end
                mp.set_property(prop, p[2])
            end }
    end
    return { picks = items, title = title, note = note }
end

local function shift(title, prop, limit)
    local v = mp.get_property_number(prop, 0)
    return { slider = true, title = title, value = v, limit = limit, step = 0.05, shown = string.format("%+.2f", v),
        set = function(n)
            if prop == "sub-delay" and hud_mute then hud_mute("sub-delay", 0.35) end
            mp.set_property_number(prop, math.max(-limit, math.min(limit, math.floor(n * 20 + 0.5) / 20)))
        end }
end

local function sleep_row()
    local minutes, items = st.sleep_minutes or 0, {}
    for _, m in ipairs({ 0, 30, 60, 90 }) do
        items[#items + 1] = { text = m == 0 and "Off" or (m .. "m"), on = minutes == m, run = function()
            st.sleep_minutes, st.sleep_end = m, m > 0 and mp.get_time() + m * 60 or nil
            st.sleep_asked = (st.sleep_asked or 0) + 1
            -- The hub keeps the time, so it survives the next episode. A new
            -- number each pick: the same minutes picked twice still count.
            mp.set_property_native("user-data/anime-hub/sleep", m + st.sleep_asked / 1000)
        end }
    end
    local left = st.sleep_end and math.ceil((st.sleep_end - mp.get_time()) / 60)
    return { picks = items, title = left and left > 0 and ("Sleep " .. left .. "m left") or "Sleep timer" }
end

-- Sub or dub (TODO 153): the hub says what this episode can switch to
-- (info.audio); a pick goes to it through user-data, like the sleep timer,
-- and the note at the top (skip-credits.lua) shows it loading.
local SWITCH_TEXT = { dub = "Loading the English dub…", sub = "Loading the Japanese audio…" }

local function version_row()
    local a = info.audio
    if type(a) ~= "table" or type(a.options) ~= "table" or #a.options < 2 then return nil end
    local items = {}
    for _, m in ipairs(a.options) do
        items[#items + 1] = { text = m == "dub" and "Dub" or "Sub", on = (st.audio_want or a.current) == m, run = function()
            st.audio_asked = (st.audio_asked or 0) + 1
            st.audio_want = m ~= a.current and m or nil
            mp.set_property_native("user-data/anime-hub/audio", m .. " " .. st.audio_asked)
            if m ~= a.current then
                -- It stops at once: the other language takes over from this spot.
                if not st.audio_paused and not mp.get_property_native("pause") then
                    st.audio_paused = true
                    mp.set_property_native("pause", true)
                end
                mp.commandv("script-message", "anime-hub-switch", utils.format_json({ state = "loading", text = SWITCH_TEXT[m] }))
            end
        end }
    end
    local title = st.audio_want and "Loading…" or (a.current == "dub" and "English dub" or "Japanese · subtitles")
    return { picks = items, title = title }
end

-- The key Settings → mpv → Keys gave an action, as the menu shows it.
local KEY_SHOWN = { MBTN_MID = "Middle click", MBTN_BACK = "Back button", MBTN_FORWARD = "Forward button", SPACE = "Space", ENTER = "Enter", TAB = "Tab", BS = "Bksp", DEL = "Del", INS = "Ins",
    HOME = "Home", END = "End", PGUP = "PgUp", PGDWN = "PgDn", UP = "↑", DOWN = "↓", LEFT = "←", RIGHT = "→",
    ESC = "Esc", SHARP = "#" }
local function key_of(action, default)
    local all = type(info.prefs) == "table" and type(info.prefs.keys) == "table" and info.prefs.keys.all
    local key = type(all) == "table" and all[action]
    if type(key) ~= "string" then return default end
    if key == "" then return nil end
    local mods, base = key:match("^(.-)([^+]+)$")
    if key:sub(-1) == "+" then mods, base = key:sub(1, -2), "+" end
    return (mods or "") .. (KEY_SHOWN[base] or base)
end

local CONTENT = {
    Playback = function()
        local ahead = mp.get_property_number("demuxer-cache-duration")
        return { picks("Speed", "speed", { { "0.75×", "0.75" }, { "1×", "1" }, { "1.25×", "1.25" }, { "1.5×", "1.5" }, { "2×", "2" } }), sleep_row(),
            { head = "Loaded ahead: " .. (ahead and clock(ahead) or "--:--") } }
    end,
    Video = function()
        return { picks("Shape", "video-aspect-override", { { "Auto", "-1" }, { "16:9", "16:9" }, { "4:3", "4:3" }, { "21:9", "2.35" } }),
            picks("Fill screen", "panscan", { { "Off", "0" }, { "On", "1" } }),
            { label = "Take a screenshot", key = key_of("screenshot", "s"), stay = true, run = function()
                mp.commandv("screenshot")
                if hud_show_msg then hud_show_msg("shot", "Screenshot saved") end
            end } }
    end,
    Audio = function()
        local rows = { { head = "Language" } }
        local version = version_row()
        if version then table.insert(rows, 1, version) end
        for _, r in ipairs(tracks("audio")) do rows[#rows + 1] = r end
        rows[#rows + 1] = shift("Delay", "audio-delay", 2)
        return rows
    end,
    Subtitles = function()
        local rows = { { head = "Language" } }
        for _, r in ipairs(tracks("sub", "None")) do rows[#rows + 1] = r end
        rows[#rows + 1] = shift("Delay", "sub-delay", 10)
        local er = st.easy_read or (type(info.easy_read) == "table" and info.easy_read) or { on = false, anchors = "bigger" }
        local function send_er(patch)
            local next_er = { on = er.on == true, anchors = er.anchors or "bigger" }
            for k, v in pairs(patch) do next_er[k] = v end
            st.easy_read = next_er
            st.easy_asked = (st.easy_asked or 0) + 1
            local msg = utils.format_json({ on = next_er.on, anchors = next_er.anchors, seq = st.easy_asked })
            mp.commandv("script-message", "anime-hub-easyread", msg)
            mp.set_property_native("user-data/anime-hub/easyread", msg)
        end
        rows[#rows + 1] = { title = "Easy-read", picks = {
            { text = "Off", on = not er.on, run = function() send_er({ on = false }) end },
            { text = "On", on = er.on == true, run = function() send_er({ on = true }) end },
        } }
        if er.on then
            local items = {}
            for _, pair in ipairs({ { "Off", "off" }, { "Bigger", "bigger" }, { "Bold", "bold" }, { "Both", "both" } }) do
                local label, val = pair[1], pair[2]
                items[#items + 1] = { text = label, on = (er.anchors or "bigger") == val, run = function() send_er({ anchors = val }) end }
            end
            rows[#rows + 1] = { picks = items, title = "Word starts" }
        end
        return rows
    end,
    Episodes = function()
        local rows = {}
        for _, e in ipairs(info.episodes or {}) do
            local name = "Episode " .. tostring(e.number)
            if type(e.title) == "string" and e.title ~= "" then name = tostring(e.number) .. "  " .. e.title end
            rows[#rows + 1] = { label = name, on = e.id == info.current, faded = e.watched and e.id ~= info.current,
                note = e.online and "online" or nil,
                run = e.id ~= info.current and function() mp.commandv("script-message", "anime-hub-go", e.id) end or nil }
        end
        if #rows == 0 then rows[1] = { head = "No episode list for this one" } end
        return rows
    end,
    Chapters = function()
        local rows, now = {}, mp.get_property_number("chapter", -1)
        for i, c in ipairs(mp.get_property_native("chapter-list") or {}) do
            if c.title ~= "Episode" then
                local name = type(c.title) == "string" and c.title ~= "" and c.title or ("Chapter " .. i)
                rows[#rows + 1] = { label = name, note = clock(c.time), on = i - 1 == now, stay = true,
                    run = function()
                        if hud_mute then hud_mute("seek", 0.45); hud_mute("chapter", 0.45) end
                        mp.commandv("seek", tostring(c.time), "absolute+exact")
                    end }
            end
        end
        if #rows == 0 then rows[1] = { head = "No chapters in this episode" } end
        return rows
    end,
}

local TABS = { panel = { "Playback", "Video", "Audio", "Subtitles" }, list = { "Episodes", "Chapters" } }

local function row_height(r)
    return r.head and 26 or (r.picks or r.slider) and 36 or 30
end

local function can_focus(r) return r.run or r.picks or r.slider end

local function row_back(ev, m, i, x, y, w, h)
    -- The row the keyboard is on.
    if m.kbd and m.focus == i then fill(ev, box(x, y, w, h, 8), "FFFFFF", 0xE8) end
end

local function draw_picks(ev, r, x, y, w, m, i)
    row_back(ev, m, i, x, y + 1, w, 34)
    write(ev, x + 10, y + 18, 4, 15, SOFTTEXT, clean(r.title))
    local widths, total = {}, 0
    for n, p in ipairs(r.picks) do
        widths[n] = math.max(32, 12 + #p.text * 7.2)
        total = total + widths[n]
    end
    local cx = x + w - total - 4
    fill(ev, box(cx, y + 5, total, 26, 8), "FFFFFF", 0xF0)
    for n, p in ipairs(r.picks) do
        local each = widths[n]
        if p.on then
            fill(ev, box(cx + 1, y + 6, each - 2, 24, 7), "FFFFFF", 0xC8)
        elseif inside(cx, y + 5, each, 26) then
            fill(ev, box(cx + 1, y + 6, each - 2, 24, 7), "FFFFFF", 0xE4)
        end
        write(ev, cx + each / 2, y + 18, 5, 14, (p.on or inside(cx, y + 5, each, 26)) and WHITE or SOFTTEXT, p.text, p.on)
        hit(cx, y + 5, each, 26, { run = p.run, stay = true, menu = true })
        cx = cx + each
    end
end

local function draw_slider(ev, r, x, y, w, m, i)
    row_back(ev, m, i, x, y + 1, w, 34)
    write(ev, x + 10, y + 18, 4, 15, SOFTTEXT, clean(r.title))
    local right = x + w - 6
    write(ev, right - 44, y + 18, 5, 13, r.value == 0 and DIM or WHITE, r.shown, false, MONO)
    hit(right - 66, y + 6, 44, 24, { menu = true, stay = true, run = function() r.set(0) end })
    local plus, minus = right - 11, x + 78
    for _, b in ipairs({ { minus, -1, "−" }, { plus, 1, "+" } }) do
        local on = inside(b[1] - 11, y + 7, 22, 22)
        if on then fill(ev, box(b[1] - 11, y + 7, 22, 22, 7), "FFFFFF", 0xE0) end
        write(ev, b[1], y + 17, 5, 17, on and WHITE or SOFTTEXT, b[3])
        hit(b[1] - 11, y + 7, 22, 22, { menu = true, stay = true, run = function() r.set(r.value + b[2] * r.step) end })
    end
    local sx, sw = minus + 16, right - 70 - 2 - (minus + 16)
    local mid, pos = sx + sw / 2, sx + sw * (r.value + r.limit) / (2 * r.limit)
    fill(ev, box(sx, y + 16, sw, 4, 2), "FFFFFF", 0xD0)
    local from, to = math.min(mid, pos), math.max(mid, pos)
    if to - from > 1 then fill(ev, box(from, y + 16, to - from, 4, 2), accent(), 0) end
    local hot = inside(sx - 6, y + 6, sw + 12, 24) or (st.drag and st.drag.slider == r.title)
    local k = hot and 7 or 5
    fill(ev, box(pos - k, y + 18 - k, k * 2, k * 2, k), "FFFFFF", 0)
    local function move(mx) r.set((math.max(0, math.min(1, (mx - sx) / sw)) * 2 - 1) * r.limit) end
    hit(sx - 6, y + 6, sw + 12, 24, { slider = r.title, drag = move, stay = true, menu = true,
        wheel = function(by) r.set(r.value + by * r.step) end })
end

local function draw_option(ev, r, x, y, w, m, i)
    local over = r.run and inside(x, y, w, 29)
    local focused = m.kbd and m.focus == i
    if r.on or over or focused or r.open then
        fill(ev, box(x, y, w, 29, 8), "FFFFFF", r.on and 0xD8 or 0xE8)
    end
    if r.icon then draw_icon(ev, r.icon, x + 16, y + 14, r.on and WHITE or SOFTTEXT, 16) end
    write(ev, x + (r.icon and 34 or 10), y + 14, 4, 15, (r.on or over) and WHITE or (r.faded and DIM or SOFTTEXT),
        clean(trim(r.label, r.note and 32 or 40)), r.on)
    if r.key then
        badge(ev, x + w - 6, y + 14, r.key)
    elseif r.sub then
        write(ev, x + w - 12, y + 13, 6, 16, DIM, "›")
    elseif r.note then
        write(ev, x + w - 10, y + 14, 6, 13, DIM, clean(r.note), false, MONO)
    end
    if r.run then hit(x, y, w, 29, { run = r.run, stay = r.stay, menu = true }) end
end

local function draw_rows(ev, rows, m, x, y, w, stop)
    m.live = rows
    local top = m.top or 0
    for i = top + 1, #rows do
        local r, h = rows[i], row_height(rows[i])
        if y + h > stop + 1 then return true end
        if r.head then
            write(ev, x + 10, y + 15, 4, 13, DIM, clean(r.head))
        elseif r.picks then
            draw_picks(ev, r, x, y, w, m, i)
        elseif r.slider then
            draw_slider(ev, r, x, y, w, m, i)
        else
            draw_option(ev, r, x, y, w, m, i)
        end
        y = y + h
    end
    return false
end

local function rows_height(rows, from)
    local h = 0
    for i = from or 1, #rows do h = h + row_height(rows[i]) end
    return h
end

local function fit_focus(m)
    -- Keep the keyboard's row in view.
    local rows = m.live
    if not rows or not m.focus or not m.room then return end
    if m.focus <= (m.top or 0) then m.top = m.focus - 1 end
    local used = 0
    for i = (m.top or 0) + 1, m.focus do used = used + row_height(rows[i]) end
    while used > m.room and m.top < m.focus - 1 do
        m.top = m.top + 1
        used = used - row_height(rows[m.top])
    end
end

local function draw_child(ev, m, parent)
    -- A right-click submenu, beside its row like any desktop menu.
    local c = m.child
    local rows = parent.sub()
    local w = 300
    local h = rows_height(rows) + 12
    local x = m.box[1] + m.box[3] + 4
    if x + w > st.w - 8 then x = m.box[1] - w - 4 end
    local y = math.max(8, math.min(H - h - 8, parent.y - 6))
    c.box = { x, y, w, h }
    fill(ev, box(x, y, w, h, 14), POP, POP_A, EDGE)
    hit(x, y, w, h, { menu = true, stay = true, run = function() end })
    draw_rows(ev, rows, c, x + 6, y + 6, w - 12, y + h)
end

local function draw_context(ev, m)
    local rows = m.rows()
    local w, h = 240, rows_height(rows) + 12
    local x, y = math.max(8, math.min(st.w - w - 8, m.x)), math.max(8, math.min(H - h - 8, m.y))
    m.box = { x, y, w, h }
    fill(ev, box(x, y, w, h, 14), POP, POP_A, EDGE)
    hit(x, y, w, h, { menu = true, stay = true, run = function() end })
    local on_child = m.child and m.child.box and inside((table.unpack or unpack)(m.child.box))
    local cy = y + 6
    for i, r in ipairs(rows) do
        r.y = cy
        if not on_child and not m.kbd and inside(x + 6, cy, w - 12, row_height(r)) and i ~= m.open then
            m.open = r.sub and i or nil
            m.child = r.sub and { top = 0 } or nil
        end
        r.open = m.open == i
        cy = cy + row_height(r)
    end
    draw_rows(ev, rows, m, x + 6, y + 6, w - 12, y + h)
    if m.open and rows[m.open] and rows[m.open].sub then draw_child(ev, m, rows[m.open]) end
end

local function draw_menu(ev)
    local m = st.menu
    if not m then return end
    if m.kind == "context" then return draw_context(ev, m) end
    local tabs, rows = TABS[m.kind], CONTENT[m.tab]()
    local w = m.kind == "list" and 360 or 330
    local x = math.max(12, math.min(st.w - w - 12, (m.anchor or st.w) - w / 2))
    local bottom = H - dock_h() - PANEL_GAP
    local room = math.min(bottom - 90 - 40 - 12, 396)
    if not m.body then
        -- One height for every tab, so the tabs never move under the mouse.
        m.body = 120
        for _, name in ipairs(tabs) do m.body = math.max(m.body, rows_height(CONTENT[name]())) end
    end
    local body = math.min(room, m.body)
    if not m.placed then
        m.placed = true
        for i, r in ipairs(rows) do
            if r.on and m.kind == "list" then
                m.focus = i
                m.top = math.max(0, i - 4)
            end
        end
    end
    m.room = body
    m.top = math.max(0, math.min(m.top, #rows - 1))
    while m.top > 0 and rows_height(rows, m.top) <= body do m.top = m.top - 1 end
    local h = 40 + body + 12
    local y = bottom - h
    m.box = { x, y, w, h }
    fill(ev, box(x, y, w, h, 16), POP, POP_A, EDGE)
    hit(x, y, w, h, { menu = true, stay = true, run = function() end })
    -- Tabs: the app's nav, one pill gliding to the picked tab.
    local tw = (w - 12) / #tabs
    for i, name in ipairs(tabs) do
        if name == m.tab then
            local tx = x + 6 + (i - 1) * tw
            m.pill = m.pill and ease(m.pill, tx, 0.34) or tx
            fill(ev, box(m.pill, y + 6, tw, 28, 9), "FFFFFF", PICK_A)
        end
    end
    for i, name in ipairs(tabs) do
        local tx, on = x + 6 + (i - 1) * tw, name == m.tab
        write(ev, tx + tw / 2, y + 20, 5, 14, (on or inside(tx, y + 6, tw, 28)) and WHITE or DIM, name, on)
        hit(tx, y + 6, tw, 28, { menu = true, stay = true, run = function()
            m.tab, m.top, m.focus, m.placed = name, 0, nil, false
        end })
    end
    m.more = draw_rows(ev, rows, m, x + 6, y + 40, w - 16, y + 40 + body)
    -- A scroll thumb, so a long list says it is long.
    local all = rows_height(rows)
    if all > body + 1 then
        local before = rows_height(rows) - rows_height(rows, m.top + 1)
        local th = math.max(24, body * body / all)
        local ty = y + 40 + (body - th) * before / math.max(1, all - body)
        fill(ev, box(x + w - 7, ty, 3, th, 1.5), "FFFFFF", 0xB0)
    end
end

-- The seek track ----------------------------------------------------------

local function draw_track(ev, x, y, w, position, duration)
    st.track = { x = x, y = y, w = w, duration = duration }
    local on = (inside(x - 6, y - 10, w + 12, 24) or st.seeking) and not st.menu
    local h = 5
    local cy = y + 2
    local color = accent()
    if not duration or duration <= 0 then
        fill(ev, box(x, cy - h / 2, w, h, h / 2), "FFFFFF", 0xD0)
        return
    end
    local function px(t) return x + w * math.max(0, math.min(1, t / duration)) end
    local here = px(position or 0)
    local bar = box(x, cy - h / 2, w, h, h / 2)
    fill(ev, bar, "FFFFFF", 0xD0)
    local function clipped(tint, a, from, to)
        fill(ev, bar, tint, a, string.format("\\clip(%.1f,0,%.1f,%d)", from, to, H + 200))
    end
    if not info.prefs or info.prefs.loaded ~= "off" then -- what mpv has loaded so far
        for _, r in ipairs(st.loaded or {}) do
            if r["end"] > r.start then clipped("FFFFFF", 0xA4, px(r.start), px(r["end"])) end
        end
    end
    if on and not st.seeking then clipped("FFFFFF", 0xA8, x, math.min(x + w, st.mouse.x)) end
    clipped("FFFFFF", 0, x, here)
    for _, p in ipairs(parts) do
        local a, b = px(p.start), px(p.stop)
        clipped(color, here > a and 0 or 0x70, a, here > a and math.min(b, here) or b)
        if here > a and here < b then clipped(color, 0x70, here, b) end
    end
    for _, c in ipairs(mp.get_property_native("chapter-list") or {}) do
        if c.time > 1 and c.time < duration - 1 then
            fill(ev, box(px(c.time) - 1, cy - h / 2 - 1, 2, h + 2, 0), GLASS, 0x50)
        end
    end
    local k = 5
    fill(ev, box(here - 13, cy - 13, 26, 26, 13), color, 0x90, "\\blur6")
    fill(ev, box(here - k, cy - k, k * 2, k * 2, k), "FFFFFF", 0)
    hit(x - 6, y - 10, w + 12, 24, {
        drag = function(mx)
            st.seeking = math.max(0, math.min(1, (mx - x) / w)) * duration
            if hud_mute then hud_mute("seek", 0.45) end
            mp.commandv("seek", tostring(st.seeking), "absolute+keyframes")
        end,
        drop = function(mx)
            if hud_mute then hud_mute("seek", 0.45) end
            mp.commandv("seek", tostring(math.max(0, math.min(1, (mx - x) / w)) * duration), "absolute+exact")
            st.seeking = nil
        end,
    })
end

local function part_at(t)
    for _, p in ipairs(parts) do
        if t >= p.start and t < p.stop then return p.kind == "op" and "Opening" or "Ending" end
    end
    local name
    for _, c in ipairs(mp.get_property_native("chapter-list") or {}) do
        if c.time <= t then name = c.title end
    end
    return name ~= "Episode" and name or nil
end

local function active_thumb()
    if info.prefs and info.prefs.thumb == "off" then return nil, nil end
    if hub_thumb then
        if hub_thumb.available and not hub_thumb.disabled and hub_thumb.width and hub_thumb.width > 0 then
            return hub_thumb, hub_thumb.target or "player_thumb"
        end
        return nil, nil
    end
    if thumb and thumb.available and not thumb.disabled and thumb.width and thumb.width > 0 then
        return thumb, "thumbfast"
    end
    return nil, nil
end

local function clear_thumb()
    if st.thumb_on then
        mp.commandv("script-message-to", st.thumb_target or "thumbfast", "clear")
        st.thumb_on = false
        st.thumb_target = nil
    end
end

local function draw_bubble(ev)
    local tr = st.track
    local on = tr and tr.duration and tr.duration > 0 and not st.menu
        and inside(tr.x, tr.y - 10, tr.w, 24) and st.slide > 0.95
    if not on then
        clear_thumb()
        return
    end
    local t = (st.mouse.x - tr.x) / tr.w * tr.duration
    local name = part_at(t)
    local label = clock(t) .. (name and name ~= "" and ("  " .. clean(trim(name, 22))) or "")
    local bw = 30 + #label * 8.6
    local x = math.max(bw / 2 + 8, math.min(st.w - bw / 2 - 8, st.mouse.x))
    local y = H - dock_h() - 42
    fill(ev, box(x - bw / 2, y, bw, 30, 15), POP, POP_A, EDGE)
    write(ev, x, y + 15, 5, 15, WHITE, label, false, MONO)
    local th, target = active_thumb()
    if th then
        local tw, th_h = th.width / st.scale, th.height / st.scale
        local bx = math.max(8, math.min(st.w - tw - 8, x - tw / 2))
        local by = y - 8 - th_h
        if th.loading then
            fill(ev, box(bx - 1, by - 1, tw + 2, th_h + 2, 4), POP, POP_A, EDGE)
            write(ev, bx + tw / 2, by + th_h / 2, 5, 13, DIM, "Loading…", false, UI)
        end
        if st.thumb_on and st.thumb_target and st.thumb_target ~= target then
            clear_thumb()
        end
        mp.commandv("script-message-to", target, "thumb", tostring(t),
            tostring(math.floor(bx * st.scale + 0.5)), tostring(math.floor(by * st.scale + 0.5)))
        st.thumb_on = true
        st.thumb_target = target
    else
        clear_thumb()
    end
end

-- The dock ------------------------------------------------------------------

local function draw_dock(ev)
    local w, top = st.w, H - dock_h()
    local position = st.seeking or mp.get_property_number("time-pos")
    local duration = mp.get_property_number("duration")
    local here = duration and duration > 0 and (position or 0) / duration or 0

    -- The title sits in the top corner and leaves with the dock, over a full-width top vignette.
    local off = dy() * 2
    local top_a = math.floor(255 - (255 - 0x6E) * st.slide + 0.5)
    fill(ev, box(-60, -120 - off, w + 120, 190, 0), "000000", top_a, "\\blur46")
    local title = clean(trim(tostring(info.title or mp.get_property("media-title") or ""), 44)):upper()
    write(ev, 30, 34 - off, 4, 27, WHITE, title, true, TITLE)
    if info.episode then write(ev, 30, 58 - off, 4, 16, SOFTTEXT, clean(trim(tostring(info.episode), 40))) end

    -- The show's colour glows behind the dock, around where you are.
    -- Wide: one row, clocks and seek bar between the play group and the
    -- buttons. Narrow: the seek bar takes the whole top row, buttons below
    -- (shedding secondary buttons only in very narrow portrait windows).
    local two = narrow()
    local rows_y = top + (two and SEEK_ROW or 0) + 22
    local seek_y = two and top + 17 or rows_y
    local time_w = 12 + (math.max(#clock(duration), 5) + 1) * 9.4
    local rx = w - 16 - 18
    local vol_w = w < NARROW and 0 or 62   -- narrow windows drop the slider
    local vx = rx - 160 - 30 - vol_w
    local show_shortcuts = w >= 480        -- Audio & Subtitles buttons (still inside Tune)
    local show_skips = w >= 400
    local show_speaker = w >= 340
    local mid = show_skips and 108 or 44
    local right_icons_left = show_shortcuts and (rx - 160) or (rx - 80)
    local speaker_x = vol_w > 0 and (vx - 24) or (right_icons_left - 40)
    local start_x = two and 18 or 212
    local edge = two and (w - 18) or (speaker_x - 24)
    local show_loaded = not (info.prefs and info.prefs.loaded == "off") and st.ahead
    local loaded_w = show_loaded and 52 or 0
    local track_x = start_x + time_w
    local track_w = edge - time_w - loaded_w - track_x
    if show_loaded and track_w < MIN_TRACK then -- the "+loaded" label gives way first
        show_loaded, track_w = false, track_w + loaded_w
    end
    track_w = math.max(0, track_w)
    fill(ev, box(track_x + track_w * here - 150, top - 12, 300, 26, 13), accent(), 0x9C, "\\blur22")
    fill(ev, box(-40, top, w + 80, dock_h() + 60, 16), GLASS, GLASS_A) -- no edge line: the skip tab grows out of it

    local left = clock(position)
    local right = st.remaining and duration and position and ("-" .. clock(duration - position)) or clock(duration)
    write(ev, start_x, seek_y, 4, 15, WHITE, left, false, MONO)
    local right_x = track_x + track_w + 10
    write(ev, right_x, seek_y, 4, 15, inside(right_x, seek_y - 14, time_w, 28) and WHITE or SOFTTEXT, right, false, MONO)
    hit(right_x, seek_y - 14, time_w, 28, { run = function() st.remaining = not st.remaining end })
    if show_loaded then
        write(ev, right_x + time_w - 14, seek_y, 4, 13, DIM, "+" .. clock(st.ahead), false, MONO)
    end
    if track_w > 0 then
        draw_track(ev, track_x, seek_y - 2, track_w, position, duration)
    else
        st.track = nil
    end

    -- Button positions first: the glide needs to know where it is going.
    local step = tonumber(info.prefs and info.prefs.skip) or 10
    local muted = mp.get_property_bool("mute")
    local function lit(...)
        for _, tab in ipairs({ ... }) do
            if st.menu and st.menu.tab == tab then return true end
        end
    end
    local sound = mp.get_property_number("volume", 100)
    local sound_icon = (muted or sound <= 0) and "muted" or sound < 50 and "quiet" or "speaker"
    local buttons = {}
    if show_skips then
        buttons[#buttons + 1] = { id = "back", cx = mid - 66, w = 52, run = function()
            if hud_mute then hud_mute("seek", 0.45) end
            mp.commandv("seek", tostring(-step), "relative+exact")
        end }
        buttons[#buttons + 1] = { id = "forward", cx = mid + 66, w = 52, run = function()
            if hud_mute then hud_mute("seek", 0.45) end
            mp.commandv("seek", tostring(step), "relative+exact")
        end }
    end
    buttons[#buttons + 1] = { id = "full", cx = rx, run = function() mp.commandv("cycle", "fullscreen") end }
    buttons[#buttons + 1] = { id = "list", cx = rx - 40, run = function() open_list("Episodes", rx - 40) end, lit = st.menu and st.menu.kind == "list" }
    buttons[#buttons + 1] = { id = "tune", cx = rx - 80, run = function() open_panel("Playback", rx - 80) end,
        lit = show_shortcuts and lit("Playback", "Video") or lit("Playback", "Video", "Audio", "Subtitles") }
    if show_shortcuts then
        buttons[#buttons + 1] = { id = "wave", cx = rx - 120, run = function() open_panel("Audio", rx - 120) end, lit = lit("Audio") }
        buttons[#buttons + 1] = { id = "subs", cx = rx - 160, run = function() open_panel("Subtitles", rx - 160) end, lit = lit("Subtitles") }
    end
    if show_speaker then
        buttons[#buttons + 1] = { id = sound_icon, cx = speaker_x, run = function()
            if hud_mute then hud_mute("volume", 0.35) end
            mp.commandv("cycle", "mute")
        end }
    end
    local aim
    for _, b in ipairs(buttons) do
        local bw = b.w or 36
        if inside(b.cx - bw / 2, rows_y - 18, bw, 36) then aim = b end
    end
    local g = st.glide
    g.a = settle(g.a, aim and 1 or 0, 0.28)
    if aim then
        -- Left and right of the seek bar are two groups: the pill never
        -- crosses it, it fades in on the other side.
        local side = aim.cx < (two and (mid + 66 + speaker_x) / 2 or track_x) and "left" or "right"
        if g.side ~= side then g.side, g.a = side, 0 end
        if g.a < 0.05 then g.x, g.width = aim.cx, aim.w or 36 end
        g.x = ease(g.x, aim.cx, 0.34)
        g.width = ease(g.width or 36, aim.w or 36, 0.34)
    end
    if g.a > 0.01 then
        local gw = g.width or 36
        fill(ev, box(g.x - gw / 2, rows_y - 16, gw, 32, 16), "FFFFFF", math.floor(255 - 36 * g.a))
    end
    for _, b in ipairs(buttons) do
        local color = (aim == b or b.lit) and WHITE or SOFTTEXT
        if b.lit then fill(ev, box(b.cx - 18, rows_y - 16, 36, 32, 16), "FFFFFF", PICK_A) end
        if b.id == "back" then
            draw_icon(ev, "back", b.cx - 10, rows_y, color, 16)
            write(ev, b.cx + 12, rows_y, 5, 13, color, tostring(step), false, MONO)
        elseif b.id == "forward" then
            draw_icon(ev, "forward", b.cx + 10, rows_y, color, 16)
            write(ev, b.cx - 12, rows_y, 5, 13, color, tostring(step), false, MONO)
        else
            draw_icon(ev, b.id, b.cx, rows_y, color, 20)
        end
        local bw = b.w or 36
        hit(b.cx - bw / 2, rows_y - 18, bw, 36, { run = b.run })
    end

    -- The main action is white, as in the app.
    local paused = mp.get_property_bool("pause")
    local over = inside(mid - 30, rows_y - 16, 60, 32)
    st.pill = settle(st.pill or 0, over and 1 or 0, 0.3)
    local grow = 2 * st.pill
    if st.pill > 0.02 then fill(ev, box(mid - 30, rows_y - 16, 60, 32, 16), "FFFFFF", math.floor(255 - 70 * st.pill), "\\blur8") end
    fill(ev, box(mid - 28 - grow, rows_y - 15, 56 + grow * 2, 30, 15), st.pill > 0.5 and "FFFFFF" or WHITE, 0)
    draw_icon(ev, paused and "play" or "pause", mid, rows_y, INK, 18)
    hit(mid - 30, rows_y - 16, 60, 32, { run = function() mp.commandv("cycle", "pause") end })

    -- Volume: a slim pill that fattens under the mouse.
    local vw = vol_w
    local top_volume = math.max(100, mp.get_property_number("volume-max", 130))
    local volume = mp.get_property_number("volume", 100)
    local level = muted and 0 or math.min(top_volume, volume) / top_volume
    local normal = 100 / top_volume
    if vw == 0 then return end
    local vol_on = inside(vx - 6, rows_y - 14, vw + 12, 28) or (st.drag and st.drag.volume)
    st.vol = settle(st.vol or 0, vol_on and 1 or 0, 0.3)
    local vh = 4 + 2 * st.vol
    -- One bar in one piece: the part above 100 % is the same shape, recoloured.
    fill(ev, box(vx, rows_y - vh / 2, vw, vh, vh / 2), "FFFFFF", 0xD0)
    if level > 0.01 then
        local bar = box(vx, rows_y - vh / 2, vw * level, vh, vh / 2)
        local split = snap(vx + vw * normal)
        fill(ev, bar, "FFFFFF", 0, string.format("\\clip(%.2f,0,%.2f,%d)", vx - 2, split, H + 200))
        if level > normal then
            fill(ev, bar, accent(), 0, string.format("\\clip(%.2f,0,%.2f,%d)", split, vx + vw + 2, H + 200))
        end
    end
    if st.vol > 0.02 then
        local k = 7 * st.vol
        fill(ev, box(vx + vw * level - k, rows_y - k, k * 2, k * 2, k), level > normal and accent() or "FFFFFF", 0)
        local shown = tostring(math.floor(volume + 0.5))
        fill(ev, box(vx + vw * level - 19, top - 36, 38, 28, 14), POP, POP_A, EDGE)
        write(ev, vx + vw * level, top - 22, 5, 14, WHITE, shown, false, MONO)
    end
    hit(vx - 6, rows_y - 14, vw + 12, 28, { volume = true, wheel = function(by)
        if hud_mute then hud_mute("volume", 0.35) end
        mp.commandv("add", "volume", tostring(by * 2))
    end, drag = function(mx)
        if hud_mute then hud_mute("volume", 0.35) end
        mp.set_property_number("volume", math.floor(math.max(0, math.min(1, (mx - vx) / vw)) * top_volume + 0.5))
        mp.set_property_bool("mute", false)
    end })
end

local redraw

local function draw()
    st.hits = {}
    moving = false
    local ev = {}
    draw_dock(ev)
    draw_menu(ev)
    draw_bubble(ev)
    screen.res_x, screen.res_y, screen.data = st.w, H, table.concat(ev, "\n")
    screen:update()
end

-- The skip button: a piece of the player that grows out of it, on Apple's
-- sheet curve. skip-credits.lua decides when and says what; this draws it.
local tab = { to = 0, from = 0, t0 = -10, dur = 0.5, text = "" }
local tab_layer = mp.create_osd_overlay("ass-events")
tab_layer.z = 20
local tab_ruler = mp.create_osd_overlay("ass-events")
tab_ruler.compute_bounds, tab_ruler.hidden = true, true
local tab_tw = { key = nil, w = 0 }
local TAB_H, TAB_R, TAB_FLARE = 34, 12, 12

local function tab_text_width(s)
    local key = tostring(st.w) .. "\0" .. s
    if tab_tw.key == key then return tab_tw.w end
    tab_ruler.res_x, tab_ruler.res_y = st.w, 720
    tab_ruler.data = string.format("{\\an7\\pos(0,0)\\fn%s\\fs16\\b1\\bord0\\shad0}%s", "Hanken Grotesk", clean(s))
    local b = tab_ruler:update()
    local w = (b and b.x1 and b.x0 and b.x1 > b.x0) and (b.x1 - b.x0) or (#s * 6.2)
    tab_tw.key, tab_tw.w = key, w
    return w
end

local function curve_x(t) return 3 * (1 - t) ^ 2 * t * 0.32 + 3 * (1 - t) * t ^ 2 * 0 + t ^ 3 end
local function curve_y(t) return 3 * (1 - t) ^ 2 * t * 0.72 + 3 * (1 - t) * t ^ 2 + t ^ 3 end

local function apple(x)
    -- cubic-bezier(.32, .72, 0, 1)
    local lo, hi = 0, 1
    for _ = 1, 14 do
        local mid = (lo + hi) / 2
        if curve_x(mid) < x then lo = mid else hi = mid end
    end
    return curve_y((lo + hi) / 2)
end

local function tab_now()
    local k = math.min(1, (mp.get_time() - tab.t0) / tab.dur)
    return tab.from + (tab.to - tab.from) * apple(k), k < 1
end

local function tab_path(l, t, R, b)
    local r, c, q = TAB_R, TAB_FLARE, 0.45
    return string.format("m %.2f %.2f b %.2f %.2f %.2f %.2f %.2f %.2f l %.2f %.2f b %.2f %.2f %.2f %.2f %.2f %.2f "
        .. "l %.2f %.2f b %.2f %.2f %.2f %.2f %.2f %.2f l %.2f %.2f b %.2f %.2f %.2f %.2f %.2f %.2f ",
        l - c, b, l - c * q, b, l, b - c * q, l, b - c,
        l, t + r, l, t + r * q, l + r * q, t, l + r, t,
        R - r, t, R - r * q, t, R, t + r * q, R, t + r,
        R, b - c, R, b - c * q, R + c * q, b, R + c, b)
end

local tab_timer
local function tab_over()
    local h = tab.hit
    return h and st.mouse.hover ~= false and st.mouse.x >= h.x and st.mouse.x <= h.x + h.w
        and st.mouse.y >= h.y and st.mouse.y <= h.y + h.h
end

local function tab_draw()
    local v, moving = tab_now()
    if tab.to == 0 and not moving then
        tab.hit = nil
        tab_layer:remove()
        return false
    end
    local w = tab_text_width(tab.text) + (tab.click and 57 or 34)
    local R = (st.w - 26) - TAB_FLARE
    local l, b = R - w, math.min(H, H - dock_h() + dy())
    local t = b - TAB_H * v
    if not moving then l, R, t = snap(l), snap(R), snap(t) end
    local over = tab.click and tab_over()
    if over ~= tab.over then
        tab.over = over
        mp.commandv("script-message", "anime-hub-skip-hover", over and "1" or "0")
    end
    local ev = { string.format("{\\an7\\pos(0,0)\\clip(0,0,%d,%.2f)\\bord0\\shad0\\1c&H%s&\\1a&H%02X&\\p1}%s{\\p0}",
        st.w, b + 1 / st.scale, over and "2A2625" or GLASS, over and 0x18 or GLASS_A, tab_path(l, t, R, t + TAB_H + 1 / st.scale)) }
    ev[#ev + 1] = string.format("{\\an4\\pos(%.2f,%.2f)\\clip(0,0,%d,%.2f)\\fn%s\\fs16\\b1\\bord0\\shad0\\1c&H%s&}%s",
        l + 17, t + TAB_H / 2, st.w, b, "Hanken Grotesk", "F1F3F3", tab.text)
    if tab.click then
        ev[#ev + 1] = string.format("{\\an7\\pos(%.2f,%.2f)\\clip(0,0,%d,%.2f)\\bord0\\shad0\\1c&H%s&\\p1}%s{\\p0}",
            snap(R - 30), snap(t + TAB_H / 2 - 8), st.w, b, accent(), icon_shape("forward", 16))
    end
    tab_layer.res_x, tab_layer.res_y, tab_layer.data = st.w, 720, table.concat(ev, "\n")
    tab_layer:update()
    tab.hit = v > 0.5 and tab.click and { x = l, y = t, w = w, h = TAB_H } or nil
    return moving
end

local function tab_tick()
    tab_timer = nil
    if tab_draw() then tab_timer = mp.add_timeout(0.008, tab_tick) end
end

local function tab_go(on)
    if tab.to == on then return end
    tab.from, tab.to, tab.t0, tab.dur = (tab_now()), on, mp.get_time(), on == 1 and 0.55 or 0.32
    if not tab_timer then tab_tick() end
end

local function tab_sync()
    tab_go(tab.label and not st.menu and 1 or 0)
    if not tab_timer then tab_draw() end
end

mp.register_script_message("anime-hub-skip-state", function(label, click, idle)
    tab.label = label ~= "" and label or nil
    tab.idle = idle == "1"
    if tab.label then tab.text, tab.click = tab.label, click == "1" end
    tab_sync()
end)

local function tab_wake()
    if tab.idle then
        tab.idle = false
        mp.commandv("script-message", "anime-hub-skip-wake")
    end
end

-- Showing and hiding --------------------------------------------------------

local SUB_LIFT, sub_home, sub_lifted = 8, nil, nil

local function lift(on)
    if on and not sub_home then
        sub_home = mp.get_property_number("sub-pos", 100)
        sub_lifted = math.min(sub_home, 100 - SUB_LIFT)
        mp.set_property_number("sub-pos", sub_lifted)
    elseif not on and sub_home then
        -- Keep a move made meanwhile (r/R): shift home by it instead of undoing it.
        local moved = mp.get_property_number("sub-pos", sub_lifted) - sub_lifted
        mp.set_property_number("sub-pos", math.max(0, math.min(150, sub_home + moved)))
        sub_home, sub_lifted = nil, nil
    end
end

local tick, hide_timer, rebind
local FRAME = 0.008 -- no more than 120 redraws a second

local function rescale_mouse()
    if not st.raw_mouse then return end
    st.mouse = { x = st.raw_mouse.x / st.scale, y = st.raw_mouse.y / st.scale, hover = st.raw_mouse.hover }
end

-- The dock rides the same curve as the skip tab, timed by the clock.
local slide = { from = 0, to = 0, t0 = -10, dur = 0.35 }

local function step()
    tick = nil
    local to, now = st.want and 1 or 0, mp.get_time()
    if slide.to ~= to then
        slide.from, slide.to, slide.t0, slide.dur = st.slide, to, now, to == 1 and 0.35 or 0.32
    end
    local k = (now - slide.t0) / slide.dur
    st.slide = k >= 1 and to or slide.from + (to - slide.from) * apple(k)
    if st.slide == 0 and not st.want then
        screen:remove()
        st.hits = {}
        tab_sync()
        rebind()
        return
    end
    st.last_draw = now
    draw() -- clears moving, so the slide's own motion is checked here
    tab_sync()
    if moving or st.slide ~= to then tick = mp.add_timeout(FRAME, step) end
end

redraw = function()
    if (st.slide > 0 or st.want) and not tick then
        -- A burst of mouse moves becomes one redraw.
        local wait = FRAME - (mp.get_time() - (st.last_draw or 0))
        if wait > 0 then tick = mp.add_timeout(wait, step) else step() end
    end
end

local function stays()
    return st.menu or st.drag or mp.get_property_bool("pause")
        or (st.mouse_active and st.mouse.hover ~= false and st.mouse.y >= H - dock_h())
end

local function poke()
    st.want = true
    lift(true)
    if hide_timer then hide_timer:kill() end
    hide_timer = mp.add_timeout(HIDE_AFTER, function()
        hide_timer = nil
        if stays() then
            poke()
        else
            st.want = false
            lift(false)
            redraw()
        end
    end)
    redraw()
end

-- The mouse -------------------------------------------------------------------

local function top_hit()
    local m = st.mouse
    for i = #st.hits, 1, -1 do
        local h = st.hits[i]
        if m.x >= h.x and m.x <= h.x + h.w and m.y >= h.y and m.y <= h.y + h.h then return h end
    end
end

local function press()
    if tab_over() then
        mp.commandv("script-message", "anime-hub-skip-click")
        return
    end
    local h, was = top_hit(), st.menu
    if not h then
        st.menu = nil
    else
        if h.drag then
            st.drag = h
            h.drag(st.mouse.x)
        elseif h.run then
            h.run()
        end
        if was and st.menu == was and not h.stay then st.menu = nil end
    end
    rebind()
    mp.add_timeout(0.06, redraw)
end

local function release()
    if st.drag and st.drag.drop then st.drag.drop(st.mouse.x) end
    st.drag = nil
    rebind()
    redraw()
end

local function on_click(e)
    if e.event == "down" or e.event == "press" then
        st.mouse_active = true
        if st.slide > 0 then poke() end
        press()
    end
    if e.event == "up" or e.event == "press" then release() end
end

local function wheel(by)
    st.mouse_active = true
    poke()
    local h = top_hit()
    if h and h.wheel then
        h.wheel(by)
    elseif st.menu and st.menu.kind ~= "context" then
        if by < 0 and not st.menu.more then return end
        st.menu.top = math.max(0, st.menu.top - by)
    elseif not st.menu then
        if hud_mute then hud_mute("volume", 0.35) end
        mp.commandv("add", "volume", tostring(by * 5))
    end
    redraw()
end

-- The keyboard, while a menu is open.
local function holder()
    local m = st.menu
    return m and m.in_child and m.child or m
end

local function move_focus(by)
    local m = holder()
    local rows = m and m.live
    if not rows then return end
    m.kbd = true
    local i = m.focus or (by > 0 and 0 or #rows + 1)
    repeat
        i = i + by
    until i < 1 or i > #rows or can_focus(rows[i])
    if i >= 1 and i <= #rows then m.focus = i end
    fit_focus(m)
end

local function switch_tab(by)
    local m = st.menu
    local tabs = TABS[m.kind]
    if not tabs then return end
    for i, name in ipairs(tabs) do
        if name == m.tab then
            m.tab = tabs[(i - 1 + by) % #tabs + 1]
            m.top, m.focus, m.placed = 0, nil, false
            return
        end
    end
end

local function side(by)
    local m, c = st.menu, holder()
    local r = c and c.live and c.focus and c.live[c.focus]
    c.kbd = true
    if r and r.picks then
        for i, p in ipairs(r.picks) do
            if p.on and r.picks[i + by] then
                r.picks[i + by].run()
                break
            end
        end
    elseif r and r.slider then
        r.set(r.value + by * r.step)
    elseif m.kind == "context" then
        if by > 0 and r and r.sub then
            m.open, m.child, m.in_child = c.focus, { top = 0, kbd = true }, true
        elseif by < 0 and m.in_child then
            m.in_child, m.open, m.child = false, nil, nil
        end
    else
        switch_tab(by)
    end
end

local function enter()
    local m, c = st.menu, holder()
    local r = c and c.live and c.focus and c.live[c.focus]
    if not r then return end
    if r.sub then return side(1) end
    if r.run then
        local was = st.menu
        r.run()
        if st.menu == was and not r.stay then st.menu = nil end
        rebind()
    end
end

local function escape()
    local m = st.menu
    if m.in_child then
        m.in_child, m.open, m.child = false, nil, nil
    else
        st.menu = nil
    end
    rebind()
end

local KEYS = { { "UP", function() move_focus(-1) end }, { "DOWN", function() move_focus(1) end },
    { "LEFT", function() side(-1) end }, { "RIGHT", function() side(1) end }, { "ENTER", enter }, { "ESC", escape },
    { "TAB", function() if st.menu.kind ~= "context" then switch_tab(1) end end } }

local bound = false
rebind = function()
    -- Only on the dock or with a menu open, so everywhere else the picture
    -- does what the user's settings and input.conf say.
    local on = (st.slide > 0 and (st.menu ~= nil or st.drag ~= nil
        or (st.mouse.hover ~= false and st.mouse.y >= H - dock_h()))) or tab_over() and true or false
    if on ~= bound then
    bound = on
    if on then
        -- A held button must not move the window instead.
        st.dragging_was = mp.get_property_bool("window-dragging")
        mp.set_property_bool("window-dragging", false)
        mp.add_forced_key_binding("MBTN_LEFT", "deck-click", on_click, { complex = true })
        mp.add_forced_key_binding("MBTN_LEFT_DBL", "deck-double", function() end)
        mp.add_forced_key_binding("WHEEL_UP", "deck-up", function() wheel(1) end)
        mp.add_forced_key_binding("WHEEL_DOWN", "deck-down", function() wheel(-1) end)
        mp.add_forced_key_binding("MBTN_RIGHT", "deck-right", function()
            if st.menu then
                st.menu = nil
                rebind()
                redraw()
            end
        end)
    else
        if st.dragging_was ~= nil then mp.set_property_bool("window-dragging", st.dragging_was) end
        for _, name in ipairs({ "deck-click", "deck-double", "deck-up", "deck-down", "deck-right" }) do
            mp.remove_key_binding(name)
        end
    end
    end
    local keys = st.menu ~= nil
    if keys ~= st.keys_bound then
        st.keys_bound = keys
        for _, k in ipairs(KEYS) do
            if keys then
                mp.add_forced_key_binding(k[1], "deck-key-" .. k[1], function()
                    if st.menu then
                        k[2]()
                        redraw()
                    end
                end, { repeatable = true })
            else
                mp.remove_key_binding("deck-key-" .. k[1])
            end
        end
    end
end

mp.observe_property("mouse-pos", "native", function(_, m)
    if type(m) ~= "table" or not m.x then return end
    local prev_raw = st.raw_mouse
    local prev_hover = st.mouse.hover
    local hover = m.hover ~= false
    local raw_moved = prev_raw ~= nil and (m.x ~= prev_raw.x or m.y ~= prev_raw.y)
    st.raw_mouse = { x = m.x, y = m.y, hover = m.hover }
    local x, y = m.x / st.scale, m.y / st.scale
    local moved = x ~= st.mouse.x or y ~= st.mouse.y
    st.mouse = { x = x, y = y, hover = m.hover }
    if hover then
        -- First hover on a new window is the window appearing under a resting
        -- cursor, not the user moving onto the dock.
        if st.had_hover and (raw_moved or not prev_hover) then
            st.mouse_active = true
        end
        st.had_hover = true
    end
    if st.drag then st.drag.drag(x) end
    if moved and st.menu then
        st.menu.kbd = false
        if st.menu.child then st.menu.child.kbd = false end
        st.menu.in_child = false
    end
    if hover and moved then tab_wake() end
    if not tab_timer then tab_draw() end
    if not hover and not stays() then
        if hide_timer then hide_timer:kill() hide_timer = nil end
        st.want = false
        lift(false)
    elseif hover and (moved or (st.mouse_active and not prev_hover)) then
        poke()
    end
    rebind()
    redraw()
end)

-- The right-click menu (Settings → Player → Right click, in player-mouse.lua).
local function context_rows()
    local function list(tab) return function() st.menu = { kind = "list", tab = tab, top = 0 } end end
    local function opens(i) return function() st.menu.open, st.menu.child = i, { top = 0 } end end
    local paused = mp.get_property_bool("pause")
    return {
        { icon = paused and "play" or "pause", label = paused and "Play" or "Pause", key = key_of("pause", "Space"), run = function() mp.commandv("cycle", "pause") end },
        { icon = "subs", label = "Subtitles", sub = CONTENT.Subtitles, run = opens(2), stay = true },
        { icon = "wave", label = "Audio", sub = CONTENT.Audio, run = opens(3), stay = true },
        { icon = "tune", label = "Speed and sleep", sub = CONTENT.Playback, run = opens(4), stay = true },
        { icon = "film", label = "Video", sub = CONTENT.Video, run = opens(5), stay = true },
        { icon = "list", label = "Episodes", run = list("Episodes") },
        { icon = "list", label = "Chapters", run = list("Chapters") },
        { icon = "next", label = "Finish episode", key = "Enter", run = function() mp.commandv("script-message", "anime-hub-finish") end },
        { icon = "full", label = "Fullscreen", key = key_of("fullscreen", "f"), run = function() mp.commandv("cycle", "fullscreen") end },
    }
end

-- The menu opens on "anime-hub-menu": from player-mouse.lua when a click
-- is set to Menu ("mouse": where the mouse is) or from a key (mid-picture).
mp.register_script_message("anime-hub-menu", function(at)
    poke()
    if st.menu then st.menu = nil
    elseif at == "mouse" then
        st.menu = { kind = "context", x = st.mouse.x, y = st.mouse.y, rows = context_rows, top = 0 }
    else
        st.menu = { kind = "context", x = st.w / 2 - 120, y = H / 2 - 160, rows = context_rows, top = 0, kbd = true, focus = 1 }
    end
    rebind()
    redraw()
end)

-- What mpv and the hub say ----------------------------------------------------

local hud_on_resize, hud_on_pos, hud_reset -- defined below

mp.observe_property("osd-dimensions", "native", function(_, d)
    if type(d) == "table" and d.h and d.h > 0 then
        st.w, st.scale = math.floor(H * d.w / d.h), d.h / H
        rescale_mouse()
        rebind()
        if not tab_timer then tab_draw() end
        if hud_on_resize then hud_on_resize() end
        redraw()
    end
end)

local second
mp.observe_property("time-pos", "number", function(_, t)
    if hud_on_pos then hud_on_pos(t) end
    local now = t and math.floor(t)
    if now ~= second then
        second = now
        redraw()
    end
end)

mp.observe_property("pause", "bool", function(_, paused)
    if paused or (st.want and not hide_timer) then poke() else redraw() end
end)

for _, name in ipairs({ "volume", "mute", "track-list", "chapter-list", "duration", "speed", "sub-delay", "audio-delay" }) do
    mp.observe_property(name, "native", function() redraw() end)
end

mp.register_script_message("anime-hub-switch", function(raw)
    local data = utils.parse_json(raw or "")
    if type(data) == "table" and data.state ~= "loading" then
        st.audio_want = nil
        if st.audio_paused then  -- no switch after all: carry on
            st.audio_paused = nil
            mp.set_property_native("pause", false)
        end
        redraw()
    end
end)

mp.register_script_message("anime-hub-info", function(raw)
    local data = utils.parse_json(raw or "")
    if type(data) ~= "table" then return end
    info = data
    if type(data.sleep) == "table" and type(data.sleep.left) == "number" then
        st.sleep_minutes, st.sleep_end = data.sleep.minutes, mp.get_time() + data.sleep.left
    end
    redraw()
end)

mp.register_script_message("anime-hub-segments", function(raw)
    mp.commandv("script-message", "anime-hub-skip-look") -- before any button is due
    local data = utils.parse_json(raw or "")
    parts = {}
    if type(data) == "table" and data.marks == true and type(data.segments) == "table" then
        for _, s in ipairs(data.segments) do
            if type(s) == "table" and type(s.start) == "number" and type(s["end"]) == "number" then
                parts[#parts + 1] = { kind = s.kind, start = s.start, stop = s["end"] }
            end
        end
    end
    redraw()
end)

mp.observe_property("demuxer-cache-state", "native", function(_, c)
    st.loaded = type(c) == "table" and c["seekable-ranges"] or nil
    local ahead = type(c) == "table" and c["cache-duration"] or nil
    local shown = ahead and math.floor(ahead)
    if shown ~= st.ahead then
        st.ahead = shown
        if mp.get_property_bool("pause") then redraw() end -- playing, the clock's tick shows it
    end
end)

mp.register_script_message("anime-hub-thumb-info", function(raw)
    hub_thumb = utils.parse_json(raw or "")
    if st.slide > 0 then redraw() end
end)

mp.register_script_message("anime-hub-easyread", function(raw)
    local data = utils.parse_json(raw or "")
    if type(data) == "table" then
        st.easy_read = { on = data.on == true, anchors = data.anchors or (st.easy_read and st.easy_read.anchors) or "bigger" }
        if hud_mute then hud_mute("sub-vis", 0.35) end
        if st.slide > 0 then redraw() end
    end
end)

mp.register_script_message("thumbfast-info", function(raw) thumb = utils.parse_json(raw or "") end)

mp.register_event("start-file", function()
    clear_thumb()
    info, parts, st.menu = {}, {}, nil
    if hud_reset then hud_reset() end
end)

mp.register_event("file-loaded", function()
    mp.commandv("script-message", "osc-visibility", "never", "no-osd")
    mp.commandv("script-message", "anime-hub-thumb-query")
    mp.commandv("script-message-to", "thumbfast", "thumbfast-info")
    mp.commandv("script-message", "anime-hub-skip-look")
    if hud_reset then hud_reset() end
    poke()
end)

-- Hotkey confirmation HUD (TODO 315): Dock uses a top-center dark-glass
-- squircle (r=10, matching Dock's panels/chips) that morphs width smoothly
-- across rapid taps, with an integrated meter for speed/volume and landed
-- timestamp for seeks. Replaces mpv's raw OSD text when osd-level=1.
local hud_layer = mp.create_osd_overlay("ass-events")
hud_layer.z = 25
if mp.get_property_number("osd-level") == 1 then
    mp.set_property_number("osd-level", 0)
end
mp.set_property_bool("user-data/anime-hub/hud", true)

local HUD_FRAME = 0.008
local HUD_HOLD, HUD_SEEK_HOLD = 1.15, 1.0
local HUD_H, HUD_R, HUD_BADGE, HUD_BADGE_R = 42, 10, 26, 7
local HUD_BAD = "8F8AEF" -- soft rose (--bad) for muted
local HUD_ICON_MAP = { audio = "wave", volume = "speaker" }
local hud = {
    active = false, want = false, kind = nil, icon = nil, title = "", sub = nil,
    dir = 1, seek_sum = 0, seek_at = -10, seek_msg_at = -10,
    vis = { x = 0, v = 0 }, kick = { x = 0, v = 0 },
    wave1 = { x = 0, v = 0 }, wave2 = { x = 0, v = 0 },
    fill = { x = 0, v = 0 }, fill_target = 0,
    needle = { x = 0.5, v = 0 }, needle_target = 0.5,
    box_w = { x = 0, v = 0 }, box_init = false, last_t = nil,
    notch = nil, fill_accent = false, split = nil, muted = false,
    ready_at = mp.get_time() + 0.65, muted_until = {},
    last_pos = nil, last_speed_at = -10, last_vol_at = -10,
    chapter_hint_at = -10, prev = {},
}
local hud_timer, hud_hide, hud_seek_check

local function hud_spring(s, target, stiff, damp, dt)
    -- Sub-stepped semi-implicit Euler: identical smooth motion at 60/120/240 Hz.
    local left = math.min(0.05, math.max(0.0005, dt))
    while left > 0 do
        local h = math.min(0.004, left)
        s.v = s.v + ((target - s.x) * stiff - s.v * damp) * h
        s.x = s.x + s.v * h
        left = left - h
    end
    if math.abs(target - s.x) < 0.0015 and math.abs(s.v) < 0.015 then
        s.x, s.v = target, 0
        return false
    end
    return true
end

hud_mute = function(kind, secs)
    hud.muted_until[kind] = math.max(hud.muted_until[kind] or 0, mp.get_time() + (secs or 0.35))
end

local function hud_is_muted(kind)
    return mp.get_time() < (hud.muted_until[kind] or 0)
end

local function fmt_speed(s)
    local r = math.floor(s * 100 + 0.5) / 100
    local str = string.format("%.2f", r):gsub("0+$", ""):gsub("%.$", "")
    return str .. "×"
end

local function measure_text(s, size, bold)
    -- Tuned to libass Hanken Grotesk glyph widths (ASS \fs includes ascender/descender).
    local w, scale = 0, (bold and 0.84 or 0.80) * size
    local i, len = 1, #s
    while i <= len do
        local b = s:byte(i)
        local step = b >= 240 and 4 or b >= 224 and 3 or b >= 192 and 2 or 1
        local ch = s:sub(i, i + step - 1)
        if ch == " " then w = w + 0.25
        elseif ch == "i" or ch == "l" or ch == "I" or ch == "." or ch == ":" or ch == "·" or ch == "'" or ch == "|" then w = w + 0.27
        elseif ch == "t" or ch == "r" or ch == "f" or ch == "j" then w = w + 0.36
        elseif ch == "m" or ch == "w" or ch == "M" or ch == "W" then w = w + 0.78
        elseif ch:match("[0-9%+%-%×%%]") then w = w + 0.54
        else w = w + 0.50 end
        i = i + step
    end
    return w * scale
end

local function track_label(kind)
    for _, t in ipairs(mp.get_property_native("track-list") or {}) do
        if t.type == kind and t.selected then
            local lang = t.lang and NAMES[t.lang:lower()] or t.lang
            local name = lang and t.title and t.title ~= "" and (lang .. " · " .. t.title) or lang or t.title or ("Track " .. t.id)
            return trim(name, 28)
        end
    end
    return nil
end

local function hud_fade(base, show)
    return string.format("%02X", math.max(0, math.min(255, math.floor(255 - (255 - base) * show + 0.5))))
end

local function hud_shape(path_str, color, base, show, extra)
    return string.format("{\\an7\\pos(0,0)\\bord0\\shad0\\1c&H%s&\\1a&H%s&%s\\p1}%s{\\p0}",
        color, hud_fade(base, show), extra or "", path_str)
end

local function hud_icon(ev, name, cx, cy, size, color, show, base)
    local key = HUD_ICON_MAP[name] or name
    if not ICON[key] then key = "speed" end
    local p = icon_shape(key, size)
    ev[#ev + 1] = string.format("{\\an7\\pos(%.2f,%.2f)\\bord0\\shad0\\1c&H%s&\\1a&H%s&\\p1}%s{\\p0}",
        cx - size / 2, cy - size / 2, color, hud_fade(base or 0, show), p)
end

local function hud_speed_icon(ev, cx, cy, size, frac, color, show)
    hud_icon(ev, "speed_arc", cx, cy, size, color, show)
    local px, py = cx, cy + 2.5 * size / 24
    local a = math.rad(165 + 210 * math.max(0, math.min(1, frac)))
    local len = 6.2 * size / 24
    local tx, ty = px + math.cos(a) * len, py + math.sin(a) * len
    local r = 1.0 * size / 24
    local deg = math.deg(a)
    local pts = {}
    arc(tx, ty, r, deg - 90, deg + 90, pts, 8)
    arc(px, py, r, deg + 90, deg + 270, pts, 8)
    ev[#ev + 1] = hud_shape(path(pts), color, 0, show)
end

local function hud_text(x, y, an, size, color, s, bold, show, base, extra)
    return string.format("{\\an%d\\pos(%.2f,%.2f)\\fn%s\\fs%d\\b%d%s\\bord0\\shad0\\1c&H%s&\\1a&H%s&}%s",
        an, x, y, UI, size, bold and 1 or 0, extra or "", color, hud_fade(base or 0, show), (clean(s)))
end

local function hud_draw()
    if not hud.active then
        hud_layer:remove()
        return false
    end
    local now = mp.get_time()
    local dt = hud.last_t and (now - hud.last_t) or HUD_FRAME
    hud.last_t = now

    local vis_target = hud.want and 1 or 0
    local moving = hud_spring(hud.vis, vis_target, hud.want and 260 or 185, hud.want and 28 or 25, dt)
    if hud_spring(hud.kick, 0, 290, 22, dt) then moving = true end
    if hud_spring(hud.wave1, 0, 260, 20, dt) then moving = true end
    if hud_spring(hud.wave2, 0, 210, 18, dt) then moving = true end
    if hud_spring(hud.fill, hud.fill_target, 270, 25, dt) then moving = true end
    if hud_spring(hud.needle, hud.needle_target, 260, 21, dt) then moving = true end

    local show = math.max(0, math.min(1, hud.vis.x))
    if not hud.want and show < 0.008 then
        hud.active, hud.box_init, hud.last_t = false, false, nil
        hud.vis.x, hud.vis.v = 0, 0
        hud_layer:remove()
        return false
    end

    local has_bar = hud.kind == "speed" or hud.kind == "volume"
    local val_w = measure_text(hud.title, 18, true)
    local sub_txt = hud.sub and hud.sub ~= "" and (hud.kind == "seek" and hud.sub or ("· " .. hud.sub)) or nil
    local sub_w = sub_txt and measure_text(sub_txt, 15, false) or 0
    local bar_w = has_bar and 84 or 0
    local right_part = has_bar and (12 + bar_w) or (sub_txt and (7 + sub_w) or 0)
    local target_w = math.floor(8 + HUD_BADGE + 10 + val_w + right_part + 14 + 0.5)
    if not hud.box_init then
        hud.box_w.x, hud.box_w.v, hud.box_init = target_w, 0, true
    elseif hud_spring(hud.box_w, target_w, 240, 26, dt) then
        moving = true
    end

    local pop = math.max(-0.04, math.min(0.14, hud.kick.x))
    local lift = (1 - show) * (hud.want and -13 or -9)
    local grow = 1.8 * pop
    local w = hud.box_w.x + grow * 2
    local x = (st.w - w) / 2
    local y = 24 + lift
    local cy = y + HUD_H / 2
    local tint = hud.muted and HUD_BAD or accent()
    local ev = {}

    -- Drop shadow + dark glass squircle (Direction C's r=10 corners) with hairline edge.
    ev[#ev + 1] = hud_shape(box(x + 8, y + 10, math.max(20, w - 16), HUD_H - 4, HUD_R), "000000", 0x6A, show, "\\blur14")
    ev[#ev + 1] = string.format("{\\an7\\pos(0,0)\\bord1\\shad0\\1c&H%s&\\1a&H%s&\\3c&HFFFFFF&\\3a&H%s&\\p1}%s{\\p0}",
        GLASS, hud_fade(0x20, show), hud_fade(0xE2, show), box(x, y, w, HUD_H, HUD_R))

    -- Left rounded icon badge (r=7 to harmonize with r=10 outer card).
    local bx = x + 8 + grow
    local bcx = bx + HUD_BADGE / 2
    ev[#ev + 1] = hud_shape(box(bx, cy - HUD_BADGE / 2, HUD_BADGE, HUD_BADGE, HUD_BADGE_R), tint, 0xD0, show)
    if hud.kind == "speed" then
        hud_speed_icon(ev, bcx, cy, 16, hud.needle.x, tint, show)
    elseif hud.kind == "seek" then
        local dir = hud.dir >= 0 and 1 or -1
        local cname = dir > 0 and "chev_r" or "chev_l"
        local w1 = math.max(-0.4, math.min(1.4, hud.wave1.x))
        local w2 = math.max(-0.4, math.min(1.4, hud.wave2.x))
        hud_icon(ev, cname, bcx - dir * 2.5 + dir * 1.8 * w1, cy, 14, tint, show, 50)
        hud_icon(ev, cname, bcx + dir * 2.5 + dir * 2.3 * w2, cy, 14, blend(tint, WHITE, math.max(0, math.min(0.55, w2 * 0.6))), show, 0)
    else
        hud_icon(ev, hud.icon or "speed", bcx, cy, 16, tint, show)
    end

    -- Value text with subtle spring pop.
    local tx = bx + HUD_BADGE + 10
    local sc = (1 + 0.04 * pop) * 100
    ev[#ev + 1] = hud_text(tx, cy, 4, 18, WHITE, hud.title, true, show, 0, string.format("\\fscx%.1f\\fscy%.1f", sc, sc))

    -- Contextual right side: integrated meter (speed/volume) or timestamp/detail.
    if has_bar then
        local mx = tx + val_w + 12
        local mh = 5
        local my = cy - mh / 2
        ev[#ev + 1] = hud_shape(box(mx, my, bar_w, mh, mh / 2), "FFFFFF", 0xD4, show)
        local f = math.max(0, math.min(1, hud.fill.x))
        local tip_x = mx + bar_w * f
        local tip_accent = hud.fill_accent or (hud.split and f > hud.split)
        if hud.notch and math.abs(f - hud.notch) > 0.035 then
            local nx = snap(mx + bar_w * hud.notch)
            ev[#ev + 1] = hud_shape(box(nx - 0.75, my - 1, 1.5, mh + 2, 0.75), "FFFFFF", 0x70, show)
        end
        if f > 0.01 then
            local bar = box(mx, my, math.max(mh, bar_w * f), mh, mh / 2)
            if hud.split and f > hud.split then
                local sx = snap(mx + bar_w * hud.split)
                ev[#ev + 1] = hud_shape(bar, WHITE, 0, show, string.format("\\clip(%.2f,0,%.2f,720)", mx - 2, sx))
                ev[#ev + 1] = hud_shape(bar, accent(), 0, show, string.format("\\clip(%.2f,0,%.2f,720)", sx, mx + bar_w + 2))
            else
                ev[#ev + 1] = hud_shape(bar, hud.fill_accent and accent() or WHITE, 0, show)
            end
            ev[#ev + 1] = hud_shape(box(tip_x - 8, cy - 8, 16, 16, 8), tip_accent and accent() or WHITE, 0xB8, show, "\\blur6")
        end
    elseif sub_txt then
        ev[#ev + 1] = hud_text(tx + val_w + 7, cy, 4, 15, SOFTTEXT, sub_txt, false, show)
    end

    hud_layer.res_x, hud_layer.res_y, hud_layer.data = st.w, H, table.concat(ev, "\n")
    hud_layer:update()
    return moving
end

local function hud_tick()
    hud_timer = nil
    if hud_draw() then
        hud_timer = mp.add_timeout(HUD_FRAME, hud_tick)
    end
end

local function hud_open(kind, hold)
    hud.active, hud.want, hud.kind = true, true, kind
    hud.kick.v = hud.kick.v + 9.0
    if kind == "seek" then
        hud.wave1.v = hud.wave1.v + 12
        hud.wave2.v = hud.wave2.v + 17
    end
    if not hud.last_t then hud.last_t = mp.get_time() - HUD_FRAME end
    if hud_hide then hud_hide:kill() end
    hud_hide = mp.add_timeout(hold or HUD_HOLD, function()
        hud_hide = nil
        if hud.active then
            hud.want = false
            hud.last_t = mp.get_time()
            if not hud_timer then hud_tick() end
        end
    end)
    if not hud_timer then hud_tick() end
end

local function hud_show_speed(val)
    val = tonumber(val) or mp.get_property_number("speed", 1)
    local frac = math.max(0, math.min(1, (math.log(math.max(0.25, math.min(4, val))) / math.log(2) + 2) / 4))
    local same = hud.active and hud.kind == "speed" and hud.vis.x > 0.1
    hud.icon, hud.title, hud.sub, hud.muted = "speed", fmt_speed(val), nil, false
    hud.fill_target, hud.needle_target, hud.notch, hud.split = frac, frac, 0.5, nil
    hud.fill_accent = math.abs(val - 1) >= 0.015
    if not same then
        hud.fill.x, hud.fill.v = frac, 0
        hud.needle.x, hud.needle.v = frac, 0
    end
    hud.last_speed_at = mp.get_time()
    hud_open("speed", HUD_HOLD)
end

local function hud_show_volume()
    local vol = mp.get_property_number("volume", 100)
    local muted = mp.get_property_bool("mute")
    local top = math.max(100, mp.get_property_number("volume-max", 130))
    local eff = muted and 0 or vol
    local frac = math.max(0, math.min(1, eff / top))
    local same = hud.active and hud.kind == "volume" and hud.vis.x > 0.1
    hud.icon = (muted or eff <= 0) and "muted" or eff < 50 and "quiet" or "speaker"
    hud.title = muted and "Muted" or string.format("%d%%", math.floor(eff + 0.5))
    hud.sub, hud.muted = nil, muted
    hud.fill_target, hud.notch, hud.split, hud.fill_accent = frac, 100 / top, 100 / top, false
    if not same then hud.fill.x, hud.fill.v = frac, 0 end
    hud.last_vol_at = mp.get_time()
    hud_open("volume", HUD_HOLD)
end

local function hud_show_seek(delta, target_pos)
    local now = mp.get_time()
    delta = tonumber(delta) or 0
    if delta == 0 then return end
    if now - hud.seek_at < 0.95 and hud.seek_sum * delta > 0 then
        hud.seek_sum = hud.seek_sum + delta
    else
        hud.seek_sum = delta
    end
    hud.seek_at = now
    local shown = math.floor(hud.seek_sum + (hud.seek_sum >= 0 and 0.5 or -0.5))
    if shown == 0 then shown = hud.seek_sum > 0 and 1 or -1 end
    hud.dir = shown >= 0 and 1 or -1
    hud.icon = shown >= 0 and "forward" or "back"
    hud.title = string.format("%+d s", shown)
    hud.sub = type(target_pos) == "number" and clock(target_pos) or nil
    hud.muted = false
    hud_open("seek", HUD_SEEK_HOLD)
end

hud_show_msg = function(icon_name, title, sub)
    hud.icon, hud.title, hud.sub, hud.muted = icon_name, title, sub, false
    hud_open("msg", HUD_HOLD)
end

local function hud_show_chapter()
    local ch = mp.get_property_number("chapter", -1)
    local list = mp.get_property_native("chapter-list") or {}
    local item = ch and ch >= 0 and list[ch + 1]
    if not item then return end
    local name = type(item.title) == "string" and item.title ~= "" and trim(item.title, 28) or ("Chapter " .. (ch + 1))
    hud_show_msg("list", "Chapter", name)
end

hud_on_resize = function()
    if hud.active and not hud_timer then hud_draw() end
end

hud_on_pos = function(t)
    if type(t) == "number" then hud.last_pos = t end
end

-- mpv's own keys the HUD answers for at osd-level 0 (Decision 118): z/x sub
-- delay, l A-B loop, A aspect. The same facts mpv's OSD line gave.
local function fmt_delay(v)
    local r = math.floor(v * 100 + 0.5) / 100
    if math.abs(r) < 0.005 then return "0.0 s" end
    return (string.format("%+.2f", r):gsub("(%.%d)0$", "%1")) .. " s"
end

local ASPECTS = { { 16 / 9, "16:9" }, { 4 / 3, "4:3" }, { 2.35, "21:9" }, { 21 / 9, "21:9" },
    { 16 / 10, "16:10" }, { 1.85, "1.85:1" }, { 2.39, "2.39:1" }, { 1, "1:1" } }

local function fmt_aspect(v)
    v = tonumber(v)
    if not v or v < 0 then return "Auto" end -- "no" (-2) and the file's own (-1)
    if v == 0 then return "Square pixels" end
    for _, a in ipairs(ASPECTS) do
        if math.abs(v - a[1]) < 0.006 then return a[2] end
    end
    return string.format("%.2f:1", v)
end

local function ab_text()
    local a, b = mp.get_property_native("ab-loop-a"), mp.get_property_native("ab-loop-b")
    a, b = type(a) == "number" and a or nil, type(b) == "number" and b or nil
    if a and b then return clock(a) .. " – " .. clock(b) end
    if a then return "A set (" .. clock(a) .. ")" end
    if b then return "B set (" .. clock(b) .. ")" end
    return "Off"
end

hud_reset = function()
    hud.ready_at = mp.get_time() + 0.65
    hud.seek_sum, hud.seek_at, hud.seek_msg_at = 0, -10, -10
    hud.last_pos = mp.get_property_number("time-pos")
    hud.prev.speed = mp.get_property_number("speed", 1)
    hud.prev.volume = mp.get_property_number("volume", 100)
    hud.prev.mute = mp.get_property_bool("mute")
    hud.prev.sid = mp.get_property("sid")
    hud.prev.aid = mp.get_property("aid")
    hud.prev.sub_vis = mp.get_property_bool("sub-visibility", true)
    hud.prev.chapter = mp.get_property_number("chapter", -1)
    hud.prev.sub_delay = mp.get_property_number("sub-delay", 0)
    hud.prev.ab = ab_text()
    hud.prev.aspect = fmt_aspect(mp.get_property_native("video-aspect-override"))
    if hud_hide then hud_hide:kill(); hud_hide = nil end
    if hud_timer then hud_timer:kill(); hud_timer = nil end
    if hud_seek_check then hud_seek_check:kill(); hud_seek_check = nil end
    hud.active, hud.want, hud.box_init, hud.last_t = false, false, false, nil
    hud.vis.x, hud.vis.v = 0, 0
    hud.kick.x, hud.kick.v = 0, 0
    hud.wave1.x, hud.wave1.v = 0, 0
    hud.wave2.x, hud.wave2.v = 0, 0
    hud_layer:remove()
end

mp.register_script_message("anime-hub-hud", function(kind, a, b, c)
    local now = mp.get_time()
    if kind == "mute-seek" then
        hud_mute("seek", 0.5)
        hud_mute("chapter", 0.5)
    elseif kind == "seek" then
        local d = tonumber(a)
        if d then
            hud.seek_msg_at = now
            local dur = mp.get_property_number("duration")
            local cur = mp.get_property_number("time-pos") or hud.last_pos or 0
            local target = math.max(0, math.min(dur or 1e9, cur + d))
            hud_show_seek(d, target)
        end
    elseif kind == "jump" then
        hud.seek_msg_at = now
        local dur = mp.get_property_number("duration")
        local pct = type(a) == "string" and tonumber(a:match("^(%d+)%%$"))
        local target = a == "Start" and 0 or (pct and dur and dur * pct / 100) or nil
        hud_show_msg("forward", target and clock(target) or tostring(a or ""), target and tostring(a) or nil)
    elseif kind == "speed" then
        if now - hud.last_speed_at > 0.05 then hud_show_speed() end
    elseif kind == "volume" then
        if now - hud.last_vol_at > 0.05 then hud_show_volume() end
    elseif kind == "chapter" then
        hud.chapter_hint_at = now
        hud.seek_msg_at = now
    elseif kind == "msg" and a and b then
        hud_show_msg(a, b, c)
    end
end)

mp.observe_property("speed", "number", function(_, v)
    if type(v) ~= "number" then return end
    local prev = hud.prev.speed
    hud.prev.speed = v
    if mp.get_time() < hud.ready_at or prev == nil or math.abs(v - prev) < 0.005 then return end
    if hud_is_muted("speed") then return end
    hud_show_speed(v)
end)

mp.observe_property("volume", "number", function(_, v)
    if type(v) ~= "number" then return end
    local prev = hud.prev.volume
    hud.prev.volume = v
    if mp.get_time() < hud.ready_at or prev == nil or math.abs(v - prev) < 0.05 then return end
    if (st.drag and st.drag.volume) or hud_is_muted("volume") then return end
    hud_show_volume()
end)

mp.observe_property("mute", "bool", function(_, v)
    local prev = hud.prev.mute
    hud.prev.mute = v
    if mp.get_time() < hud.ready_at or prev == nil or v == prev then return end
    if (st.drag and st.drag.volume) or hud_is_muted("volume") then return end
    hud_show_volume()
end)

mp.observe_property("sid", "string", function(_, v)
    local prev = hud.prev.sid
    hud.prev.sid = v
    -- The hub gives a custom subtitle its saved delay a moment after the
    -- switch: that belongs to the track change, not a z/x press.
    if v ~= prev then hud_mute("sub-delay", 1.2) end
    if mp.get_time() < hud.ready_at or prev == nil or v == prev then return end
    if hud_is_muted("subs") then return end
    if not v or v == "no" then hud_show_msg("subs", "Subtitles", "Off")
    else hud_show_msg("subs", "Subtitles", track_label("sub") or ("Track " .. v)) end
end)

mp.observe_property("sub-visibility", "bool", function(_, v)
    local prev = hud.prev.sub_vis
    hud.prev.sub_vis = v
    if mp.get_time() < hud.ready_at or prev == nil or v == prev then return end
    -- Easy-read on from Settings arrives in info, not as a live message; it
    -- hides and restores native subs itself and sends its own HUD for `v` —
    -- but not for picture subtitles (PGS/VobSub), which it leaves alone.
    local er = st.easy_read or (type(info.easy_read) == "table" and info.easy_read)
    local codec = mp.get_property("current-tracks/sub/codec")
    local picture = codec == "hdmv_pgs_subtitle" or codec == "dvd_subtitle" or codec == "dvb_subtitle" or codec == "xsub"
    if (er and er.on and not picture) or hud_is_muted("sub-vis") or hud_is_muted("subs") then return end
    hud_show_msg("subs", "Subtitles", v and "On" or "Off")
end)

mp.observe_property("aid", "string", function(_, v)
    local prev = hud.prev.aid
    hud.prev.aid = v
    if mp.get_time() < hud.ready_at or prev == nil or v == prev then return end
    if hud_is_muted("audio") then return end
    if not v or v == "no" then hud_show_msg("wave", "Audio", "Off")
    else hud_show_msg("wave", "Audio", track_label("audio") or ("Track " .. v)) end
end)

mp.observe_property("sub-delay", "number", function(_, v)
    if type(v) ~= "number" then return end
    local prev = hud.prev.sub_delay
    hud.prev.sub_delay = v
    if mp.get_time() < hud.ready_at or prev == nil or math.abs(v - prev) < 0.0005 then return end
    if hud_is_muted("sub-delay") then return end
    hud_show_msg("subs", "Sub delay", fmt_delay(v))
end)

local function on_ab_loop()
    local now_ab, prev = ab_text(), hud.prev.ab
    hud.prev.ab = now_ab
    if mp.get_time() < hud.ready_at or prev == nil or now_ab == prev then return end
    hud_show_msg("loop", "A-B loop", now_ab)
end
mp.observe_property("ab-loop-a", "native", on_ab_loop)
mp.observe_property("ab-loop-b", "native", on_ab_loop)

mp.observe_property("video-aspect-override", "native", function(_, v)
    local shown, prev = fmt_aspect(v), hud.prev.aspect
    hud.prev.aspect = shown
    if mp.get_time() < hud.ready_at or prev == nil or shown == prev then return end
    if hud_is_muted("aspect") then return end
    hud_show_msg("film", "Aspect", shown)
end)

mp.observe_property("chapter", "number", function(_, v)
    local prev = hud.prev.chapter
    hud.prev.chapter = v
    if mp.get_time() < hud.ready_at or prev == nil or v == prev then return end
    if hud_is_muted("chapter") then return end
    if mp.get_time() - hud.chapter_hint_at < 0.45 then
        hud_show_chapter()
    end
end)

mp.register_event("seek", function()
    local now = mp.get_time()
    if now < hud.ready_at or st.seeking or hud_is_muted("seek") then return end
    if now - hud.seek_msg_at < 0.15 then return end
    local pre, pre_ch = hud.last_pos, hud.prev.chapter
    if hud_seek_check then hud_seek_check:kill() end
    hud_seek_check = mp.add_timeout(0.05, function()
        hud_seek_check = nil
        if mp.get_time() - hud.seek_msg_at < 0.2 or hud_is_muted("seek") then return end
        local ch = mp.get_property_number("chapter", -1)
        if pre_ch and ch and ch ~= pre_ch and not hud_is_muted("chapter") then
            hud_show_chapter()
            return
        end
        local post = mp.get_property_number("time-pos")
        if type(pre) == "number" and type(post) == "number" then
            if post < 0.5 and pre > 2 then
                hud_show_msg("forward", "00:00", "Start")
            elseif math.abs(post - pre) >= 0.4 then
                hud_show_seek(post - pre, post)
            end
        end
    end)
end)
