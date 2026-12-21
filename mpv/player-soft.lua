-- Anime Hub: the "Soft" player look, Decision 52. Everything is ASS
-- drawn on OSD overlays in a 720-high space whose width follows the window.
-- Works alone (it reads mpv's properties); the hub adds the show's name, its
-- colour and the episode list (script-message anime-hub-info) and the
-- opening/ending ranges (anime-hub-segments). Picked episodes go through
-- skip-credits.lua, which already owns "quit and tell the hub".
local utils = require "mp.utils"

local RES_Y = 720
local BAR_Y, BAR_H = 622, 6       -- the seek bar
local ROW_Y = 670                 -- centre of the button row
local SIDE = 40                   -- left and right edge of the bar
local ZONE_Y = 606                -- below this the mouse is on the controls
local HIDE_AFTER = 2              -- seconds without the mouse moving
local UI, TITLE = "Hanken Grotesk", "Barlow Condensed"
local MENU_ROWS = 9

local info = {}                   -- what the hub said about this episode
local segments = {}               -- { {kind, start, stop} }
local ui = { w = 1280, scale = 1, opacity = 0, hit = {}, menu = nil,
    mouse = { x = 0, y = 0, hover = false }, raw_mouse = nil, mouse_active = false, had_hover = false }
local back, front, hover_layer
local thumb = nil                 -- thumbfast's size, when the user has it
local hub_thumb = nil             -- Anime Hub's built-in previewer (player-thumb.lua)

-- Drawing ---------------------------------------------------------------

local function snap(v)
    -- Onto the screen's own pixels: an edge between two pixels looks soft.
    return math.floor(v * ui.scale + 0.5) / ui.scale
end

local function rr(x, y, w, h, r, hole)
    -- A rounded box as a drawing path; `hole` winds it the other way, which
    -- cuts it out of the shape before it.
    local l, t, R, b = snap(x), snap(y), snap(x + w), snap(y + h)
    r = math.min(r, (R - l) / 2, (b - t) / 2)
    local c = r * 0.5523
    if hole then
        return string.format("m %.2f %.2f b %.2f %.2f %.2f %.2f %.2f %.2f l %.2f %.2f b %.2f %.2f %.2f %.2f %.2f %.2f "
            .. "l %.2f %.2f b %.2f %.2f %.2f %.2f %.2f %.2f l %.2f %.2f b %.2f %.2f %.2f %.2f %.2f %.2f ",
            l + r, t, l + r - c, t, l, t + r - c, l, t + r,
            l, b - r, l, b - r + c, l + r - c, b, l + r, b,
            R - r, b, R - r + c, b, R, b - r + c, R, b - r,
            R, t + r, R, t + r - c, R - r + c, t, R - r, t)
    end
    return string.format("m %.2f %.2f l %.2f %.2f b %.2f %.2f %.2f %.2f %.2f %.2f l %.2f %.2f b %.2f %.2f %.2f %.2f %.2f %.2f "
        .. "l %.2f %.2f b %.2f %.2f %.2f %.2f %.2f %.2f l %.2f %.2f b %.2f %.2f %.2f %.2f %.2f %.2f ",
        l + r, t, R - r, t, R - r + c, t, R, t + r - c, R, t + r,
        R, b - r, R, b - r + c, R - r + c, b, R - r, b,
        l + r, b, l + r - c, b, l, b - r + c, l, b - r,
        l, t + r, l, t + r - c, l + r - c, t, l + r, t)
end

local function disc(x, y, r)
    -- A circle, unsnapped (rr snaps to screen pixels): at the seek bar's
    -- height its edges sit on the bar's own.
    local c = r * 0.5523
    return string.format("m %.2f %.2f b %.2f %.2f %.2f %.2f %.2f %.2f b %.2f %.2f %.2f %.2f %.2f %.2f "
        .. "b %.2f %.2f %.2f %.2f %.2f %.2f b %.2f %.2f %.2f %.2f %.2f %.2f",
        x, y - r, x + c, y - r, x + r, y - c, x + r, y,
        x + r, y + c, x + c, y + r, x, y + r,
        x - c, y + r, x - r, y + c, x - r, y,
        x - r, y - c, x - c, y - r, x, y - r)
end

local function poly(points)
    local out = {}
    for i = 1, #points, 2 do
        out[#out + 1] = string.format("%s %.2f %.2f", i == 1 and "m" or "l", points[i], points[i + 1])
    end
    return table.concat(out, " ") .. " "
end

local function arc(cx, cy, r, from, to, out, steps)
    for i = 0, steps do
        local t = math.rad(from + (to - from) * i / steps)
        out[#out + 1] = cx + r * math.cos(t)
        out[#out + 1] = cy + r * math.sin(t)
    end
    return out
end

local K = 1   -- icon units to screen units, while an icon is being built

local function whole(width)
    return math.max(1, math.floor(width * K * ui.scale + 0.5)) / ui.scale
end

local function along(v, width)
    -- A straight stroke's centre, so both its edges land on whole pixels.
    local dev = v * ui.scale
    if math.floor(width * ui.scale + 0.5) % 2 == 0 then return math.floor(dev + 0.5) / ui.scale end
    return (math.floor(dev) + 0.5) / ui.scale
end

local function pen(width, ...)
    -- Round strokes through the given x, y pairs.
    local pts, out, w = { ... }, {}, whole(width)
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
        out[#out + 1] = poly(p)
    end
    return table.concat(out)
end

local function curve(width, cx, cy, radius, from, to)
    -- One smooth bent stroke with round ends, not many short ones.
    local w = whole(width)
    local r, R, p = w / 2, radius * K, {}
    cx, cy = cx * K, cy * K
    arc(cx, cy, R + r, from, to, p, 24)
    arc(cx + R * math.cos(math.rad(to)), cy + R * math.sin(math.rad(to)), r, to, to + 180, p, 10)
    arc(cx, cy, R - r, to, from, p, 24)
    arc(cx + R * math.cos(math.rad(from)), cy + R * math.sin(math.rad(from)), r, from + 180, from + 360, p, 10)
    return poly(p)
end

local function blob(points, r)
    -- A filled shape with very round corners.
    local n, p, pts = #points / 2, {}, {}
    for i, v in ipairs(points) do pts[i] = v * K end
    r = r * K
    for i = 1, n do
        local a, c, b = (i - 2) % n, (i - 1) % n, i % n
        local ax, ay = pts[a * 2 + 1], pts[a * 2 + 2]
        local x, y = pts[c * 2 + 1], pts[c * 2 + 2]
        local bx, by = pts[b * 2 + 1], pts[b * 2 + 2]
        local la, lb = math.sqrt((ax - x) ^ 2 + (ay - y) ^ 2), math.sqrt((bx - x) ^ 2 + (by - y) ^ 2)
        for s = 0, 12 do
            local t = s / 12
            p[#p + 1] = (1 - t) ^ 2 * (x + (ax - x) * r / la) + 2 * t * (1 - t) * x + t ^ 2 * (x + (bx - x) * r / lb)
            p[#p + 1] = (1 - t) ^ 2 * (y + (ay - y) * r / la) + 2 * t * (1 - t) * y + t ^ 2 * (y + (by - y) * r / lb)
        end
    end
    return poly(p)
end

local function dot(x, y, w, r) return rr(x * K, y * K, w * K, w * K, r * K) end

local function outline(x, y, w, h, r, width)
    -- An outline with the same thickness on all four sides.
    local t = whole(width)
    local l, u = snap(x * K), snap(y * K)
    local W, H2 = snap((x + w) * K) - l, snap((y + h) * K) - u
    return rr(l, u, W, H2, r * K) .. rr(l + t, u + t, W - 2 * t, H2 - 2 * t, math.max(0, r * K - t), true)
end

local function speaker() return blob({ 2.5, 9.5, 6.5, 9.5, 12, 5, 12, 19, 6.5, 14.5, 2.5, 14.5 }, 1.1) end

local function corners()
    return curve(2.2, 8, 8, 4, 180, 270) .. pen(2.2, 4, 8, 4, 9.5) .. pen(2.2, 8, 4, 9.5, 4)
        .. curve(2.2, 16, 8, 4, 270, 360) .. pen(2.2, 20, 8, 20, 9.5) .. pen(2.2, 14.5, 4, 16, 4)
        .. curve(2.2, 8, 16, 4, 90, 180) .. pen(2.2, 4, 14.5, 4, 16) .. pen(2.2, 8, 20, 9.5, 20)
        .. curve(2.2, 16, 16, 4, 0, 90) .. pen(2.2, 20, 14.5, 20, 16) .. pen(2.2, 14.5, 20, 16, 20)
end

-- Built for the exact screen they appear on: scaling a finished shape blurs it.
local ICONS = {
    play = function() return blob({ 6, 3, 22, 12, 6, 21 }, 5) end,
    pause = function() return pen(3.2, 8.5, 5, 8.5, 19) .. pen(3.2, 15.5, 5, 15.5, 19) end,
    back = function() return pen(2.4, 11.5, 6, 5.5, 12, 11.5, 18) .. pen(2.4, 19, 6, 13, 12, 19, 18) end,
    forward = function() return pen(2.4, 12.5, 6, 18.5, 12, 12.5, 18) .. pen(2.4, 5, 6, 11, 12, 5, 18) end,
    volume = function() return speaker() .. curve(2, 12, 12, 4.5, -38, 38) .. curve(2, 12, 12, 8.5, -38, 38) end,
    quiet = function() return speaker() .. curve(2, 12, 12, 4.5, -38, 38) end,
    muted = function() return speaker() .. pen(2, 16, 9.5, 21, 14.5) .. pen(2, 21, 9.5, 16, 14.5) end,
    subs = function()
        return outline(2, 5, 20, 14, 4.5, 2.2) .. pen(2.2, 6.5, 10.5, 12, 10.5) .. pen(2.2, 6.5, 14, 9, 14) .. pen(2.2, 13, 14, 17.5, 14)
    end,
    audio = function()
        return pen(2.2, 4, 10, 4, 14) .. pen(2.2, 8, 7, 8, 17) .. pen(2.2, 12, 4, 12, 20) .. pen(2.2, 16, 7, 16, 17) .. pen(2.2, 20, 10, 20, 14)
    end,
    list = function() return pen(2.2, 4, 6, 20, 6) .. pen(2.2, 4, 12, 20, 12) .. pen(2.2, 4, 18, 13, 18) end,
    tune = function()
        return pen(2.2, 3.5, 7.5, 20.5, 7.5) .. pen(2.2, 3.5, 16.5, 20.5, 16.5) .. dot(12.5, 4, 7, 3.5) .. dot(4.5, 13, 7, 3.5)
    end,
    next = function() return pen(2.4, 6.5, 6, 12.5, 12, 6.5, 18) .. pen(2.4, 17.5, 6, 17.5, 18) end,
    film = function() return outline(2.5, 4.5, 19, 15, 4.5, 2.2) .. pen(2.2, 9, 12, 15, 12) end,
    speed = function()
        return curve(2.2, 12, 14.5, 8, 150, 390) .. pen(2.2, 12, 14.5, 16.6, 9.6) .. dot(10.6, 13.1, 2.8, 1.4)
    end,
    speed_arc = function()
        return curve(2.2, 12, 14.5, 8, 150, 390) .. dot(10.4, 12.9, 3.2, 1.6)
    end,
    chev_r = function() return pen(2.5, 9, 5.5, 15.5, 12, 9, 18.5) end,
    chev_l = function() return pen(2.5, 15, 5.5, 8.5, 12, 15, 18.5) end,
    loop = function()
        return curve(2.2, 12, 12, 7.5, 40, 320) .. pen(2.2, 18.1, 3.4, 17.75, 7.2, 14, 6.85)
    end,
    shot = function()
        return outline(3, 6.5, 18, 13, 3.8, 2.1) .. pen(2.2, 9.2, 5.2, 14.8, 5.2) .. outline(8.5, 9.5, 7, 7, 3.5, 1.9)
    end,
    full = corners,
}

local built = {}

local function icon_shape(name, size)
    size = size or 24
    -- An even number of screen pixels: the box has a true middle.
    local pixels = math.floor(size * ui.scale / 2 + 0.5) * 2
    local key = name .. "/" .. pixels .. "/" .. ui.scale
    if not built[key] then
        K = pixels / ui.scale / 24
        built[key] = ICONS[name]()
        K = 1
    end
    return built[key]
end

local function bgr(hex)
    local r, g, b = hex:match("#(%x%x)(%x%x)(%x%x)")
    if not r then return "FFFFFF" end
    return (b .. g .. r):upper()
end

local function accent() return bgr(info.accent or "#f2a46f") end

local function alpha(base)
    -- base 0 = solid, 255 = gone; the whole UI fades through ui.opacity.
    return string.format("%02X", math.floor(255 - (255 - base) * ui.opacity + 0.5))
end

local function shape(path, color, base, extra)
    return string.format("{\\an7\\pos(0,0)\\bord0\\shad0\\1c&H%s&\\1a&H%s&%s\\p1}%s{\\p0}", color, alpha(base), extra or "", path)
end

local function tab_lift() return 31 * (ui.tab_v or 0) end

local function text(x, y, an, size, color, s, font, bold, base)
    return string.format("{\\an%d\\pos(%.1f,%.1f)\\fn%s\\fs%d\\b%d\\bord0\\shad1\\4c&H000000&\\4a&H%s&\\1c&H%s&\\1a&H%s&}%s",
        an, snap(x), snap(y), font or UI, size, bold and 1 or 0, alpha(math.max(150, base or 0)), color, alpha(base or 0), s)
end

local function mix(a, b, t)
    -- Two BGR colours, t of the way from a to b.
    local out = ""
    for i = 1, 5, 2 do
        local x, y = tonumber(a:sub(i, i + 1), 16), tonumber(b:sub(i, i + 1), 16)
        out = out .. string.format("%02X", math.floor(x + (y - x) * t + 0.5))
    end
    return out
end

local function escape(s)
    -- libass has no \\ escape: a zero-width no-break space after each
    -- backslash keeps \N, \n and \h in names literal (as mpv's osc.lua does).
    return (tostring(s or ""):gsub("\\", "\\\239\187\191"):gsub("{", "\\{"):gsub("}", "\\}"):gsub("[\r\n]+", " "))
end

local hud_mute, hud_show_msg -- defined in the hotkey HUD section below

local function clock(t)
    if type(t) ~= "number" then return "--:--" end
    t = math.max(0, math.floor(t))
    local h, m, s = math.floor(t / 3600), math.floor(t / 60) % 60, t % 60
    if h > 0 then return string.format("%d:%02d:%02d", h, m, s) end
    return string.format("%02d:%02d", m, s)
end

-- Motion: every value is a small spring, so things overshoot a little and
-- settle instead of sliding at one speed. The screen redraws by itself until
-- everything has come to rest.
local springs, unsettled = {}, false
local ripples, floats = {}, {}

local function spring(name, target, stiff)
    local s = springs[name]
    if not s then
        s = { x = target, v = 0 }
        springs[name] = s
    end
    s.v = (s.v + (target - s.x) * (stiff or 0.2)) * 0.68
    s.x = s.x + s.v
    if math.abs(target - s.x) < 0.004 and math.abs(s.v) < 0.004 then
        s.x, s.v = target, 0
    else
        unsettled = true
    end
    return s.x
end

local function kick(name, amount)
    local s = springs[name]
    if s then s.v = s.v + amount end
end

local function ring(cx, cy, r, w)
    return rr(cx - r, cy - r, r * 2, r * 2, r) .. rr(cx - r + w, cy - r + w, (r - w) * 2, (r - w) * 2, r - w, true)
end

local function draw_effects(ev)
    -- Rings spreading from a click, and "+10" drifting up from a skip.
    for i = #ripples, 1, -1 do
        local e = ripples[i]
        e.t = e.t + 0.055
        if e.t >= 1 then
            table.remove(ripples, i)
        else
            local k = 1 - (1 - e.t) ^ 3
            ev[#ev + 1] = shape(ring(e.x, e.y, 18 + 26 * k, 2.4 * (1 - e.t) + 0.4), accent(), 90 + 165 * e.t)
            unsettled = true
        end
    end
    for i = #floats, 1, -1 do
        local e = floats[i]
        e.t = e.t + 0.03
        if e.t >= 1 then
            table.remove(floats, i)
        else
            local k = 1 - (1 - e.t) ^ 3
            ev[#ev + 1] = text(e.x, e.y - 44 * k, 5, 22, "FFFFFF", e.label, UI, true, math.floor(255 * e.t ^ 3))
            unsettled = true
        end
    end
end

local function icon(ev, name, cx, cy, scale, turn, base, color)
    -- 24 units wide, drawn around its centre. At rest it is exact; only the
    -- moment it moves is it scaled.
    local s = scale or 1
    if math.abs(s - 1) < 0.005 then s = 1 end
    local moving = s ~= 1 or (turn and math.abs(turn) > 0.05)
    ev[#ev + 1] = string.format("{\\an7\\pos(%.2f,%.2f)%s\\bord0\\shad0\\1c&H%s&\\1a&H%s&\\p1}%s{\\p0}",
        snap(cx - 12 * s), snap(cy - 12 * s),
        moving and string.format("\\org(%.1f,%.1f)\\fscx%.2f\\fscy%.2f\\frz%.1f", cx, cy, s * 100, s * 100, turn or 0) or "",
        color or "FFFFFF", alpha(base or 0), icon_shape(name))
end

-- The seek bar ----------------------------------------------------------

local function bar_pieces(duration)
    -- The bar's stretches: chapter to chapter, openings and endings marked.
    local cuts, seen = { 0, duration }, {}
    for _, c in ipairs(mp.get_property_native("chapter-list") or {}) do
        if c.time > 0 and c.time < duration then cuts[#cuts + 1] = c.time end
    end
    for _, s in ipairs(segments) do
        cuts[#cuts + 1] = s.start
        cuts[#cuts + 1] = math.min(s.stop, duration)
    end
    table.sort(cuts)
    local pieces, last = {}, nil
    for _, t in ipairs(cuts) do
        if last and t - last > duration * 0.004 then
            local mark = false
            for _, s in ipairs(segments) do
                if (last + t) / 2 >= s.start and (last + t) / 2 < s.stop then mark = true end
            end
            pieces[#pieces + 1] = { from = last, to = t, mark = mark }
            last = t
        elseif not last then
            last = t
        end
        seen[t] = true
    end
    return pieces
end

local function lens(a, b, cy, h, swell, at)
    -- The bar as an outline: round at both ends, swelling around the mouse.
    local r, top, bottom = h / 2, {}, {}
    local function half(x)
        local v = h / 2
        if swell > 0.01 and at then v = v + swell * math.exp(-((x - at) / 34) ^ 2) end
        local edge = math.min(x - a, b - x)
        if edge < r then v = v * math.sqrt(math.max(0, 1 - ((r - edge) / r) ^ 2)) end
        return v
    end
    -- Fine steps through both round ends, wider ones between them.
    for i = 0, 6 do top[#top + 1] = a + math.min(r, (b - a) / 2) * i / 6 end
    local x = a + r + 5
    while x < b - r do
        top[#top + 1] = x
        x = x + 5
    end
    for i = 6, 0, -1 do top[#top + 1] = b - math.min(r, (b - a) / 2) * i / 6 end
    local pts = {}
    for _, v in ipairs(top) do
        pts[#pts + 1] = v
        pts[#pts + 1] = cy - half(v)
    end
    for i = #top, 1, -1 do
        pts[#pts + 1] = top[i]
        pts[#pts + 1] = cy + half(top[i])
    end
    return poly(pts)
end

-- The skip pill sits next to the line, never on it. Cut, not shortened: the
-- bar keeps its scale. ui.bar_cut: where draw_bar stops the bar this frame.
local function cut(x) return ui.bar_cut and math.min(x, ui.bar_cut) or x end

-- "BBGGRR" into numbers, and back.
local function rgb(hex)
    return tonumber(hex:sub(5, 6), 16), tonumber(hex:sub(3, 4), 16), tonumber(hex:sub(1, 2), 16)
end

local function bar_look(x, played)
    -- What draw_bar's layers add up to at x: red, green, blue, strength 0-1.
    -- played: true/false gives that look whatever the playing position.
    local b = ui.bar
    local r, g, bl, o = 255, 255, 255, (255 - 190) / 255
    if not b or not b.duration or b.duration <= 0 then return r, g, bl, (255 - 200) / 255 end
    local t = b.duration * (x - b.x0) / (b.x1 - b.x0)
    local mark = false
    for _, seg in ipairs(segments) do
        if t >= seg.start and t < seg.stop then mark = true end
    end
    if b.join and x >= b.join.from then mark = b.join.mark end -- the piece run on under the taper
    if mark then
        r, g, bl = rgb(accent())
        o = (255 - 102) / 255
    end
    local tr, tg, tb = r, g, bl
    if played or (played == nil and t <= (ui.drag_to or mp.get_property_number("time-pos") or 0)) then return tr, tg, tb, 1 end
    if not info.prefs or info.prefs.loaded ~= "off" then
        for _, range in ipairs(ui.loaded or {}) do
            if t >= range.start and t < range["end"] then
                local top = (255 - 164) / 255 -- white over what is there
                local all = top + o * (1 - top)
                r = (255 * top + r * o * (1 - top)) / all
                g = (255 * top + g * o * (1 - top)) / all
                bl = (255 * top + bl * o * (1 - top)) / all
                o = all
                break
            end
        end
    end
    if ui.bar_hover_x and x <= ui.bar_hover_x then
        local top = (255 - 150) / 255 -- hover preview over what is there
        local all = top + o * (1 - top)
        r = (tr * top + r * o * (1 - top)) / all
        g = (tg * top + g * o * (1 - top)) / all
        bl = (tb * top + bl * o * (1 - top)) / all
        o = all
    end
    return r, g, bl, o
end

local function draw_bar(ev, x0, x1, position, duration, heat, hover_x, knob)
    local w, cy = x1 - x0, BAR_Y + BAR_H / 2
    ui.bar = { x0 = x0, x1 = x1, duration = duration }
    if not duration or duration <= 0 then
        ev[#ev + 1] = shape(rr(x0, BAR_Y, w, BAR_H, BAR_H / 2), "FFFFFF", 200)
        return
    end
    local pos = math.max(0, math.min(position or 0, duration))
    local color, head = accent(), x0 + w * pos / duration
    ui.bar.head = head
    local swell = 0
    local ranges = (not info.prefs or info.prefs.loaded ~= "off") and ui.loaded or {}
    -- Only under the mouse: chasing the playing position would never settle,
    -- and the screen would redraw at full speed for as long as the bar shows.
    local at = hover_x and spring("bar:x", hover_x, 0.3) or head
    if not hover_x then springs["bar:x"] = nil end
    local h = BAR_H
    -- Near the skip pill the knob shrinks to the bar's own height, reached
    -- just as it touches the taper, then runs into it like the bar does.
    local kr, cut_x, shrink = 5, ui.tab_left, 1
    if cut_x then
        local s = math.max(0, math.min(1, (cut_x - head - h / 2) / 20))
        kr = h / 2 + (5 - h / 2) * s * s * (3 - 2 * s)
        shrink = kr / 5
    end
    ui.bar_cut = cut_x
    local list = {}
    for _, p in ipairs(bar_pieces(duration)) do
        local a, b = x0 + w * p.from / duration, x0 + w * p.to / duration - 3
        if b - a > 0.5 and not (cut_x and a >= cut_x - h and #list > 0) then
            list[#list + 1] = { a = a, b = b, mark = p.mark }
        end
    end
    if cut_x and #list > 0 then
        -- No round end beside the skip pill's taper, it shows as a dark
        -- notch: the piece under the taper's start runs on past it flat, and
        -- one that would start just short of it was left out above.
        local last = list[#list]
        last.b = math.max(last.b, cut_x + h)
        ui.bar.join = { from = last.a, mark = last.mark }
    end
    for _, p in ipairs(list) do
        local a, b = p.a, p.b
        local tint, outline = p.mark and color or "FFFFFF", lens(a, b, cy, h, swell, at)
        ev[#ev + 1] = shape(outline, tint, p.mark and 102 or 190)
        for _, r in ipairs(ranges) do -- what mpv has loaded so far
            local from, to = math.max(a, x0 + w * r.start / duration), math.min(b, x0 + w * r["end"] / duration)
            if to > from then
                ev[#ev + 1] = shape(outline, "FFFFFF", 164, string.format("\\clip(%.1f,0,%.1f,720)", from, cut(to)))
            end
        end
        local ahead = hover_x and math.min(b, hover_x)
        if ahead and ahead > a then -- how far a click would land
            ev[#ev + 1] = shape(outline, tint, 150, string.format("\\clip(%.1f,0,%.1f,720)", a - 2, cut(ahead)))
        end
        local fill = math.min(b, head)
        if fill > a then
            ev[#ev + 1] = shape(outline, tint, 0, string.format("\\clip(%.1f,0,%.1f,720)", a - 2, cut(fill)))
        end
    end
    if hover_x and heat > 0.02 then -- rounds off where the preview ends
        local k = math.max(0.1, h / 2 + swell)
        ev[#ev + 1] = shape(rr(hover_x - k, cy - k, k * 2, k * 2, k), "FFFFFF", 0)
    end
    -- The knob and its glow go in `knob`, past the bar's cut: a straight clip
    -- through the glow shows as a hard edge. The glow shrinks with the knob
    -- and fades as the knob runs into the taper.
    if heat > 0.02 then
        -- A steady size, faded in with the hover (growing it read as a jump).
        local fade_h = math.min(1, math.max(0, heat))
        local sunk = cut_x and math.max(0, math.min(1, (cut_x + kr - head) / (2 * kr))) or 1
        local g = 15 * shrink
        knob = knob or ev
        if sunk > 0.01 then
            knob[#knob + 1] = shape(rr(head - g, cy - g, g * 2, g * 2, g), color, 255 - 130 * fade_h * sunk, "\\blur" .. math.floor(7 * shrink + 0.5))
        end
        ui.bar.knob = { x = head, r = kr, o = fade_h }
        -- Beside the skip pill tab_draw draws the knob, over the taper it
        -- runs into.
        if not cut_x then knob[#knob + 1] = shape(disc(head, cy, kr), "FFFFFF", math.floor(255 * (1 - fade_h) + 0.5)) end
    end
end

local function bar_time(x)
    local b = ui.bar
    if not b or not b.duration or b.duration <= 0 then return nil end
    return math.max(0, math.min(1, (x - b.x0) / (b.x1 - b.x0))) * b.duration
end

local function part_name(t)
    for _, s in ipairs(segments) do
        if t >= s.start and t < s.stop then return s.kind == "op" and "Opening" or "Ending" end
    end
    local name = nil
    for _, c in ipairs(mp.get_property_native("chapter-list") or {}) do
        if c.time <= t then name = c.title end
    end
    return name ~= "Episode" and name or nil
end

-- The menus -------------------------------------------------------------

local LANGS = { ja = "Japanese", jpn = "Japanese", en = "English", eng = "English", de = "German", ger = "German",
    deu = "German", es = "Spanish", spa = "Spanish", fr = "French", fre = "French", fra = "French",
    it = "Italian", ita = "Italian", pt = "Portuguese", por = "Portuguese", ru = "Russian", rus = "Russian",
    ar = "Arabic", ara = "Arabic", zh = "Chinese", chi = "Chinese", zho = "Chinese", ko = "Korean", kor = "Korean" }

local function track_rows(kind)
    local rows = {}
    for _, t in ipairs(mp.get_property_native("track-list") or {}) do
        if t.type == kind then
            local label = t.lang and LANGS[t.lang:lower()] or t.lang or ("Track " .. t.id)
            if t.title and t.title ~= "" then label = t.lang and (label .. " · " .. t.title) or t.title end
            rows[#rows + 1] = { label = label, on = t.selected, run = function()
                if hud_mute then hud_mute(kind == "sub" and "subs" or "audio", 0.35) end
                mp.set_property_number(kind == "sub" and "sid" or "aid", t.id)
            end }
        end
    end
    return rows
end

local function fit(s, chars)
    if #s <= chars then return s end
    local cut = chars - 1
    while cut > 1 and s:byte(cut + 1) and s:byte(cut + 1) >= 128 and s:byte(cut + 1) < 192 do cut = cut - 1 end
    return s:sub(1, cut) .. "…"
end

-- The panel, the lists and the right-click menu ---------------------------

local function inside(x, y, w, h)
    local m = ui.mouse
    return m.hover ~= false and m.x >= x and m.x <= x + w and m.y >= y and m.y <= y + h
end

local hits -- where the menus being drawn leave their click areas

local function add_hit(x, y, w, h, f)
    f.x, f.y, f.w, f.h, f.keep = x, y, w, h, f.stay or false
    hits[#hits + 1] = f
end

local function fill(ev, path, color, a, tags) ev[#ev + 1] = shape(path, color, a or 0, tags) end
local function write(ev, x, y, an, size, color, s, bold) ev[#ev + 1] = text(x, y, an, size, color, s, UI, bold) end

local function small_icon(ev, name, cx, cy, color, size)
    ev[#ev + 1] = string.format("{\\an7\\pos(%.2f,%.2f)\\bord0\\shad0\\1c&H%s&\\1a&H%s&\\p1}%s{\\p0}",
        snap(cx - size / 2), snap(cy - size / 2), color, alpha(0), icon_shape(name, size))
end

local WHITE, SOFTTEXT, DIM = "F1F3F3", "C6C9C9", "928C8C"

local function badge(ev, x, y, key)
    local w = math.max(22, 10 + #key * 8)
    fill(ev, rr(x - w, y - 11, w, 22, 7), "FFFFFF", 0xE0)
    write(ev, x - w / 2, y, 5, 13, SOFTTEXT, key)
end

local TABS = { panel = { "Playback", "Video", "Audio", "Subtitles" }, list = { "Episodes", "Chapters" } }

local function open_at(kind, tab, anchor)
    local m = ui.menu
    if m and m.tab == tab then
        ui.menu = nil
    elseif m and m.kind == kind then
        -- Another button of the same panel: it stays where it is.
        ui.menu = { kind = kind, tab = tab, top = 0, anchor = m.anchor, body = m.body, pill = m.pill }
    else
        ui.menu = { kind = kind, tab = tab, top = 0, anchor = anchor }
    end
end

local function picks(title, prop, list)
    local current, items = mp.get_property(prop), {}
    for _, p in ipairs(list) do
        items[#items + 1] = { text = p[1], on = current == p[2] or (tonumber(current) and tonumber(current) == tonumber(p[2])),
            run = function()
                if prop == "speed" and hud_mute then hud_mute("speed", 0.35) end
                if prop == "video-aspect-override" and hud_mute then hud_mute("aspect", 0.35) end
                mp.set_property(prop, p[2])
            end }
    end
    return { picks = items, title = title }
end

local function shift(prop, limit)
    local v = mp.get_property_number(prop, 0)
    return { slider = true, title = "Delay", value = v, limit = limit, step = 0.05, shown = string.format("%+.2f", v),
        set = function(n)
            if prop == "sub-delay" and hud_mute then hud_mute("sub-delay", 0.35) end
            mp.set_property_number(prop, math.max(-limit, math.min(limit, math.floor(n * 20 + 0.5) / 20)))
        end }
end

local function sleep_row()
    local minutes, items = ui.sleep_minutes or 0, {}
    for _, m in ipairs({ 0, 30, 60, 90 }) do
        items[#items + 1] = { text = m == 0 and "Off" or (m .. "m"), on = minutes == m, run = function()
            ui.sleep_minutes, ui.sleep_end = m, m > 0 and mp.get_time() + m * 60 or nil
            ui.sleep_asked = (ui.sleep_asked or 0) + 1
            -- The hub keeps the time, so it survives the next episode. A new
            -- number each pick: the same minutes picked twice still count.
            mp.set_property_native("user-data/anime-hub/sleep", m + ui.sleep_asked / 1000)
        end }
    end
    local left = ui.sleep_end and math.ceil((ui.sleep_end - mp.get_time()) / 60)
    return { picks = items, title = left and left > 0 and ("Sleep " .. left .. "m left") or "Sleep timer" }
end

local function options(rows, kind)
    for _, r in ipairs(track_rows(kind)) do
        rows[#rows + 1] = { label = r.label, on = r.on, run = r.run, stay = true }
    end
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
        items[#items + 1] = { text = m == "dub" and "Dub" or "Sub", on = (ui.audio_want or a.current) == m, run = function()
            ui.audio_asked = (ui.audio_asked or 0) + 1
            ui.audio_want = m ~= a.current and m or nil
            mp.set_property_native("user-data/anime-hub/audio", m .. " " .. ui.audio_asked)
            if m ~= a.current then
                -- It stops at once: the other language takes over from this spot.
                if not ui.audio_paused and not mp.get_property_native("pause") then
                    ui.audio_paused = true
                    mp.set_property_native("pause", true)
                end
                mp.commandv("script-message", "anime-hub-switch", utils.format_json({ state = "loading", text = SWITCH_TEXT[m] }))
            end
        end }
    end
    local title = ui.audio_want and "Loading…" or (a.current == "dub" and "English dub" or "Japanese · subtitles")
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
        options(rows, "audio")
        rows[#rows + 1] = shift("audio-delay", 2)
        return rows
    end,
    Subtitles = function()
        local rows = { { head = "Language" }, { label = "None", on = not mp.get_property_native("sid"), stay = true,
            run = function()
                if hud_mute then hud_mute("subs", 0.35) end
                mp.set_property("sid", "no")
            end } }
        options(rows, "sub")
        rows[#rows + 1] = shift("sub-delay", 10)
        local er = ui.easy_read or (type(info.easy_read) == "table" and info.easy_read) or { on = false, anchors = "bigger" }
        local function send_er(patch)
            local next_er = { on = er.on == true, anchors = er.anchors or "bigger" }
            for k, v in pairs(patch) do next_er[k] = v end
            ui.easy_read = next_er
            ui.easy_asked = (ui.easy_asked or 0) + 1
            local msg = utils.format_json({ on = next_er.on, anchors = next_er.anchors, seq = ui.easy_asked })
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

local function row_height(r) return r.head and 26 or (r.picks or r.slider) and 36 or 30 end

local function rows_height(rows, from)
    local h = 0
    for i = from or 1, #rows do h = h + row_height(rows[i]) end
    return h
end

local function row_back(ev, m, i, x, y, w, h)
    if m.kbd and m.focus == i then fill(ev, rr(x, y, w, h, 8), "FFFFFF", 0xE8) end
end

local function draw_picks(ev, r, x, y, w, m, i)
    row_back(ev, m, i, x, y + 1, w, 34)
    write(ev, x + 10, y + 18, 4, 15, SOFTTEXT, escape(r.title))
    local widths, sum = {}, 0
    for n, p in ipairs(r.picks) do
        widths[n] = math.max(32, 12 + #p.text * 7.2)
        sum = sum + widths[n]
    end
    local cx = x + w - sum - 4
    fill(ev, rr(cx, y + 5, sum, 26, 8), "FFFFFF", 0xF0)
    for n, p in ipairs(r.picks) do
        local each = widths[n]
        local on = inside(cx, y + 5, each, 26)
        if p.on or on then fill(ev, rr(cx + 1, y + 6, each - 2, 24, 7), "FFFFFF", p.on and 0xC8 or 0xE4) end
        write(ev, cx + each / 2, y + 18, 5, 14, (p.on or on) and WHITE or SOFTTEXT, p.text, p.on)
        add_hit(cx, y + 5, each, 26, { run = p.run, stay = true })
        cx = cx + each
    end
end

local function draw_slider(ev, r, x, y, w, m, i)
    row_back(ev, m, i, x, y + 1, w, 34)
    write(ev, x + 10, y + 18, 4, 15, SOFTTEXT, r.title)
    local right = x + w - 6
    write(ev, right - 44, y + 18, 5, 13, r.value == 0 and DIM or WHITE, r.shown)
    add_hit(right - 66, y + 6, 44, 24, { stay = true, run = function() r.set(0) end })
    local plus, minus = right - 11, x + 78
    for _, b in ipairs({ { minus, -1, "−" }, { plus, 1, "+" } }) do
        local on = inside(b[1] - 11, y + 7, 22, 22)
        if on then fill(ev, rr(b[1] - 11, y + 7, 22, 22, 7), "FFFFFF", 0xE0) end
        write(ev, b[1], y + 17, 5, 17, on and WHITE or SOFTTEXT, b[3])
        add_hit(b[1] - 11, y + 7, 22, 22, { stay = true, run = function() r.set(r.value + b[2] * r.step) end })
    end
    local sx, sw = minus + 16, right - 70 - 2 - (minus + 16)
    local mid, pos = sx + sw / 2, sx + sw * (r.value + r.limit) / (2 * r.limit)
    fill(ev, rr(sx, y + 16, sw, 4, 2), "FFFFFF", 0xD0)
    local from, to = math.min(mid, pos), math.max(mid, pos)
    if to - from > 1 then fill(ev, rr(from, y + 16, to - from, 4, 2), accent(), 0) end
    local k = inside(sx - 6, y + 6, sw + 12, 24) and 7 or 5
    fill(ev, rr(pos - k, y + 18 - k, k * 2, k * 2, k), "FFFFFF", 0)
    local function move(mx) r.set((math.max(0, math.min(1, (mx - sx) / sw)) * 2 - 1) * r.limit) end
    add_hit(sx - 6, y + 6, sw + 12, 24, { drag = move, stay = true, wheel = function(by) r.set(r.value + by * r.step) end })
end

local function draw_option(ev, r, x, y, w, m, i)
    local under = r.run and inside(x, y, w, 29)
    if r.on or under or r.open or (m.kbd and m.focus == i) then
        fill(ev, rr(x, y, w, 29, 8), "FFFFFF", r.on and 0xD8 or 0xE8)
    end
    if r.icon then small_icon(ev, r.icon, x + 16, y + 14, r.on and WHITE or SOFTTEXT, 16) end
    write(ev, x + (r.icon and 34 or 10), y + 14, 4, 15, (r.on or under) and WHITE or (r.faded and DIM or SOFTTEXT),
        escape(fit(r.label, r.note and 32 or 40)), r.on)
    if r.key then
        badge(ev, x + w - 6, y + 14, r.key)
    elseif r.sub then
        write(ev, x + w - 12, y + 13, 6, 16, DIM, "›")
    elseif r.note then
        write(ev, x + w - 10, y + 14, 6, 13, DIM, escape(r.note))
    end
    if r.run then add_hit(x, y, w, 29, { run = r.run, stay = r.stay }) end
end

local function draw_rows(ev, rows, m, x, y, w, stop)
    m.live = rows
    for i = (m.top or 0) + 1, #rows do
        local r, h = rows[i], row_height(rows[i])
        if y + h > stop + 1 then return true end
        if r.head then
            write(ev, x + 10, y + 15, 4, 13, DIM, escape(r.head))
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

local function card(ev, x, y, w, h, r)
    fill(ev, rr(x, y, w, h, r), "1B1716", 20, "\\bord1\\3c&HFFFFFF&\\3a&H" .. alpha(225) .. "&")
end

local function fit_focus(m)
    if not (m.live and m.focus and m.room) then return end
    if m.focus <= (m.top or 0) then m.top = m.focus - 1 end
    local used = 0
    for i = (m.top or 0) + 1, m.focus do used = used + row_height(m.live[i]) end
    while used > m.room and m.top < m.focus - 1 do
        m.top = m.top + 1
        used = used - row_height(m.live[m.top])
    end
end

local function draw_context(ev, m)
    local rows = m.rows()
    local w, h = 240, rows_height(rows) + 12
    local x, y = math.max(8, math.min(ui.w - w - 8, m.x)), math.max(8, math.min(RES_Y - h - 8, m.y))
    m.box = { x, y, w, h }
    card(ev, x, y, w, h, 14)
    local on_child = m.child and m.child.box and inside((table.unpack or unpack)(m.child.box))
    local cy = y + 6
    for i, r in ipairs(rows) do
        r.y = cy
        if not on_child and not m.kbd and i ~= m.open and inside(x + 6, cy, w - 12, row_height(r)) then
            m.open = r.sub and i or nil
            m.child = r.sub and { top = 0 } or nil
        end
        r.open = m.open == i
        cy = cy + row_height(r)
    end
    draw_rows(ev, rows, m, x + 6, y + 6, w - 12, y + h)
    local parent = m.open and rows[m.open]
    if parent and parent.sub then
        local c, sub = m.child, parent.sub()
        local cw, ch = 300, rows_height(sub) + 12
        local cx = x + w + 4
        if cx + cw > ui.w - 8 then cx = x - cw - 4 end
        local top = math.max(8, math.min(RES_Y - ch - 8, parent.y - 6))
        c.box = { cx, top, cw, ch }
        card(ev, cx, top, cw, ch, 14)
        draw_rows(ev, sub, c, cx + 6, top + 6, cw - 12, top + ch)
    end
end

local function draw_menu(ev, hit)
    local m = ui.menu
    if not m then return end
    hits = hit
    if m.kind == "context" then return draw_context(ev, m) end
    local tabs, rows = TABS[m.kind], CONTENT[m.tab]()
    local w = m.kind == "list" and 360 or 330
    local x = math.max(12, math.min(ui.w - w - 12, (m.anchor or ui.w) - w / 2))
    local bottom = BAR_Y - 16
    local room = math.min(bottom - 100 - 40 - 12, 396)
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
    card(ev, x, y, w, h, 16)
    local tw = (w - 12) / #tabs
    for i, name in ipairs(tabs) do
        local tx = x + 6 + (i - 1) * tw
        if name == m.tab then
            -- The same glide as Deck's tabs: straight there, no bounce.
            if not m.pill or math.abs(tx - m.pill) < 0.5 then
                m.pill = tx
            else
                m.pill = m.pill + (tx - m.pill) * 0.34
                unsettled = true
            end
            fill(ev, rr(m.pill, y + 6, tw, 28, 9), "FFFFFF", 0xDB)
        end
    end
    for i, name in ipairs(tabs) do
        local tx, on = x + 6 + (i - 1) * tw, name == m.tab
        write(ev, tx + tw / 2, y + 20, 5, 14, (on or inside(tx, y + 6, tw, 28)) and WHITE or DIM, name, on)
        add_hit(tx, y + 6, tw, 28, { stay = true, run = function() m.tab, m.top, m.focus, m.placed = name, 0, nil, false end })
    end
    m.more = draw_rows(ev, rows, m, x + 6, y + 40, w - 16, y + 40 + body)
    local all = rows_height(rows)
    if all > body + 1 then -- a scroll thumb, so a long list says it is long
        local before = all - rows_height(rows, m.top + 1)
        local th = math.max(24, body * body / all)
        fill(ev, rr(x + w - 7, y + 40 + (body - th) * before / math.max(1, all - body), 3, th, 1.5), "FFFFFF", 0xB0)
    end
end

local function over(x, y, w, h)
    local m = ui.mouse
    return m.hover ~= false and m.x >= x and m.x <= x + w and m.y >= y and m.y <= y + h
end

local function near(cx)
    -- How close the mouse is along the button row, 0 to 1: neighbours swell a
    -- little too, like a dock.
    local m = ui.mouse
    if ui.menu or m.hover == false or math.abs(m.y - ROW_Y) > 34 then return 0 end
    return math.max(0, 1 - math.abs(m.x - cx) / 74) ^ 1.5
end

local function clicked(name, x)
    kick("tap:" .. name, 0.42)
    ripples[#ripples + 1] = { x = x, y = ROW_Y, t = 0 }
end

local function tooltip(ev, label, cx, heat)
    if heat < 0.03 or #floats > 0 or ui.menu then return end -- a "+10" is rising through that spot
    local bw = 24 + #label * 8.2
    local y = ROW_Y - 62 - 8 * heat
    local x = math.max(bw / 2 + 8, math.min(ui.w - bw / 2 - 8, cx))
    local base = math.floor(255 * (1 - math.min(1, heat)))
    ev[#ev + 1] = shape(rr(x - bw / 2, y - 14, bw, 28, 14), "120F0E", math.max(35, base))
    ev[#ev + 1] = text(x, y, 5, 15, "FFFFFF", label, UI, true, base)
end

local function button(ev, hit, name, cx, run, draw)
    local on = over(cx - 25, ROW_Y - 25, 50, 50)
    local heat = spring("hover:" .. name, on and 1 or 0)
    local lift = spring("near:" .. name, near(cx), 0.3)
    local tap = spring("tap:" .. name, 0, 0.26)
    local glow = math.min(1, math.max(0, heat))
    if glow > 0.02 then
        ev[#ev + 1] = shape(rr(cx - 26, ROW_Y - 26 - 4 * lift, 52, 52, 26), accent(), 255 - 125 * glow, "\\blur10")
    end
    local scale = 1 + 0.26 * lift + 0.08 * heat - 0.5 * math.abs(tap)
    local y = ROW_Y - 4 * lift
    local color = mix("FFFFFF", accent(), 0.4 * glow)
    if draw then
        draw(cx, y, scale, tap, heat, color)
    else
        icon(ev, name, cx, y, scale, 0, 40 - 40 * math.min(1, lift + heat), color)
    end
    hit[#hit + 1] = { x = cx - 25, y = ROW_Y - 25, w = 50, h = 50, run = function()
        clicked(name, cx)
        run()
    end }
end

local function draw_back()
    -- The two soft shadows only change with the window and the fade.
    local w = ui.w
    back.res_x, back.res_y = w, RES_Y
    back.data = table.concat({
        shape(rr(-60, 620, w + 120, 180, 0), "000000", 60, "\\blur46"),
        shape(rr(-60, -120, w + 120, 190, 0), "000000", 110, "\\blur46"),
    }, "\n")
    back:update()
end

local function draw_front()
    local ev, hit, tips = {}, {}, {}
    local position, duration = mp.get_property_number("time-pos"), mp.get_property_number("duration")
    local w = ui.w

    ev[#ev + 1] = text(SIDE, 30, 7, 36, "FFFFFF",
        escape(fit(tostring(info.title or mp.get_property("media-title") or ""), 70)):upper(), TITLE, true)
    if info.episode then
        ev[#ev + 1] = text(SIDE, 70, 7, 18, "E1E4E4", escape(info.episode))
    end

    local left, right = clock(position), clock(duration)
    ev[#ev + 1] = text(SIDE, BAR_Y + BAR_H / 2, 4, 18, "FFFFFF", left, UI, true)
    local loaded = (not info.prefs or info.prefs.loaded ~= "off") and ui.ahead
    local extra = loaded and 62 or 0
    if ui.remaining and duration and position then right = "-" .. clock(duration - position) end
    local right_w = 12 + #right * 10
    -- The skip pill takes their place on the line, so they step up above it.
    local time_y = BAR_Y + BAR_H / 2 - tab_lift()
    local right_hot = inside(w - SIDE - extra - right_w, time_y - 15, right_w, 30)
    ev[#ev + 1] = text(w - SIDE - extra, time_y, 6, 18, right_hot and "FFFFFF" or "C6C9C9", right, UI, true)
    hit[#hit + 1] = { x = w - SIDE - extra - right_w, y = time_y - 15, w = right_w, h = 30,
        run = function() ui.remaining = not ui.remaining end }
    if loaded then ev[#ev + 1] = text(w - SIDE, time_y, 6, 15, "92908C", "+" .. clock(loaded), UI) end
    local inset = 14 + math.max(#left, #right) * 9.5
    local on_bar = ui.mouse.hover ~= false and ui.mouse.y >= BAR_Y - 12 and ui.mouse.y <= BAR_Y + BAR_H + 12
        and ui.mouse.x >= SIDE + inset and ui.mouse.x <= w - SIDE - inset - extra
    ui.bar_hover_x = on_bar and ui.mouse.x or nil
    local bar_from, knob = #ev + 1, {}
    draw_bar(ev, SIDE + inset, w - SIDE - inset - extra, ui.drag_to or position, duration,
        spring("hover:bar", (on_bar or ui.drag_to) and 1 or 0), ui.bar_hover_x, knob)
    if ui.bar_cut then
        for i = bar_from, #ev do
            if not ev[i]:find("\\clip", 1, true) then
                ev[i] = ev[i]:gsub("^{", string.format("{\\clip(0,0,%d,720)", ui.bar_cut), 1)
            end
        end
    end
    -- After the cut: a straight clip through the glow shows as a hard edge.
    for _, e in ipairs(knob) do ev[#ev + 1] = e end

    local volume = mp.get_property_number("volume", 100)
    local muted = mp.get_property_bool("mute")
    local x = 32 + 23
    if (info.episodes and #info.episodes > 0) or mp.get_property_number("chapter-list/count", 0) > 0 then
        button(ev, hit, "list", x, function() open_at("list", "Episodes", 212) end)
        x = x + 50
    end
    local sound = mp.get_property_number("volume", 100)
    button(ev, hit, (muted or sound <= 0) and "muted" or sound < 50 and "quiet" or "volume", x,
        function()
            if hud_mute then hud_mute("volume", 0.35) end
            mp.commandv("cycle", "mute")
        end)
    local sx, sw = x + 28, 90
    local on_slider = ui.slide or over(sx - 10, ROW_Y - 22, sw + 20, 44)
    local heat = spring("hover:slider", on_slider and 1 or 0)
    local sh = 5 + 3 * heat
    local top_volume = math.max(100, mp.get_property_number("volume-max", 130))
    ui.top_volume = top_volume
    local level = muted and 0 or math.min(top_volume, volume) / top_volume
    local normal = 100 / top_volume
    ev[#ev + 1] = shape(rr(sx, ROW_Y - sh / 2, sw, sh, sh / 2), "FFFFFF", 190)
    if level > 0.01 then -- one bar in one piece: above 100 % it just changes colour
        local bar, split = rr(sx, ROW_Y - sh / 2, sw * level, sh, sh / 2), snap(sx + sw * normal)
        ev[#ev + 1] = shape(bar, "FFFFFF", 0, string.format("\\clip(%.2f,0,%.2f,720)", sx - 2, split))
        if level > normal then
            ev[#ev + 1] = shape(bar, accent(), 0, string.format("\\clip(%.2f,0,%.2f,720)", split, sx + sw + 2))
        end
    end
    if heat > 0.02 then
        local kx, k = sx + sw * spring("slider:x", level, 0.34), math.max(0.1, 8 * heat)
        ev[#ev + 1] = shape(rr(kx - 13, ROW_Y - 13, 26, 26, 13), accent(), 255 - 125 * math.min(1, heat), "\\blur6")
        ev[#ev + 1] = shape(rr(kx - k, ROW_Y - k, k * 2, k * 2, k), level > normal and accent() or "FFFFFF", 0)
        tips[#tips + 1] = function() tooltip(ev, string.format("%d", muted and 0 or sound), kx, heat) end
    end
    ui.slider = { x = sx, w = sw }

    local mid = w / 2
    local function skipper(name, label, cx, seconds)
        local sign = seconds > 0 and 1 or -1
        button(ev, hit, name, cx, function()
            local now = mp.get_time()
            ui.skip_sum = (ui.skip_at and now - ui.skip_at < 0.9 and (ui.skip_sum or 0) * seconds > 0) and ui.skip_sum + seconds or seconds
            ui.skip_at = now
            floats[#floats + 1] = { x = cx, y = ROW_Y - 30, t = 0, label = string.format("%+d s", ui.skip_sum) }
            if hud_mute then hud_mute("seek", 0.45) end
            mp.commandv("seek", tostring(seconds), "relative+exact")
        end, function(bx, y, scale, tap, hot, color)
            local shift = sign * (11 + 3 * math.min(1, hot) + 26 * math.abs(tap))
            icon(ev, name, bx + shift, y, scale * 0.84, 0, 40 - 40 * math.min(1, hot), color)
            ev[#ev + 1] = text(bx - sign * 15, y, 5, math.floor(17 * scale + 0.5), color, tostring(math.abs(seconds)), UI, true)
        end)
    end
    local step = tonumber(info.prefs and info.prefs.skip) or 10
    skipper("back", "Back " .. step .. " s", mid - 96, -step)
    local paused = mp.get_property_bool("pause")
    local hot = over(mid - 30, ROW_Y - 30, 60, 60)
    local glow, tap = spring("hover:play", hot and 1 or 0), spring("tap:play", 0, 0.26)
    local bloom = spring("near:play", near(mid), 0.3)
    local morph = spring("morph", paused and 1 or 0, 0.16)
    local r = 26 + 4 * bloom + 2 * glow - 12 * math.abs(tap)
    local py = ROW_Y - 3 * bloom
    if glow > 0.02 then
        ev[#ev + 1] = shape(rr(mid - r - 8, py - r - 8, (r + 8) * 2, (r + 8) * 2, r + 8), accent(), 255 - 120 * math.min(1, glow), "\\blur12")
    end
    ev[#ev + 1] = shape(rr(mid - r, py - r, r * 2, r * 2, r), "FFFFFF", 209 - 40 * math.min(1, math.max(0, glow)))
    local m = math.max(0, math.min(1, morph))
    local size = 1 + 0.14 * bloom - 0.3 * math.abs(tap)
    if m < 0.98 then icon(ev, "pause", mid, py, size * (1 - 0.45 * m), 90 * m, math.floor(255 * m)) end
    if m > 0.02 then icon(ev, "play", mid, py, size * (0.55 + 0.45 * m), -90 * (1 - m), math.floor(255 * (1 - m))) end
    hit[#hit + 1] = { x = mid - 30, y = ROW_Y - 30, w = 60, h = 60, run = function()
        clicked("play", mid)
        mp.commandv("cycle", "pause")
    end }
    skipper("forward", "Forward " .. step .. " s", mid + 96, step)

    local rx = w - 32 - 23
    local full = mp.get_property_bool("fullscreen")
    button(ev, hit, "full", rx, function() mp.commandv("cycle", "fullscreen") end)
    button(ev, hit, "tune", rx - 50, function() open_at("panel", "Playback", rx - 100) end)
    button(ev, hit, "audio", rx - 100, function() open_at("panel", "Audio", rx - 100) end)
    button(ev, hit, "subs", rx - 150, function() open_at("panel", "Subtitles", rx - 100) end)
    for _, show in ipairs(tips) do show() end
    draw_effects(ev)

    draw_menu(ev, hit)
    ui.hit = hit
    front.res_x, front.res_y, front.data = w, RES_Y, table.concat(ev, "\n")
    front:update()
end

local redraw -- defined below
local tick, last_draw = nil, 0
local FRAME = 0.008 -- no more than 120 redraws a second

local function keep_moving()
    if unsettled and not tick and ui.opacity > 0 then
        tick = mp.add_timeout(FRAME, function()
            tick = nil
            redraw()
        end)
    end
    unsettled = false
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
    if ui.thumb_on then
        mp.commandv("script-message-to", ui.thumb_target or "thumbfast", "clear")
        ui.thumb_on = false
        ui.thumb_target = nil
    end
end

local function draw_hover()
    -- Under the mouse on the bar: the time, the part's name, and the preview
    -- picture (Anime Hub's player-thumb.lua or thumbfast). Its own layer.
    local b = ui.bar
    local t = b and ui.mouse.y >= BAR_Y - 12 and ui.mouse.y <= BAR_Y + BAR_H + 12
        and ui.mouse.x >= b.x0 and ui.mouse.x <= b.x1 and bar_time(ui.mouse.x)
    if not t or ui.opacity < 1 then
        clear_thumb()
        hover_layer:remove()
        return
    end
    local name = part_name(t)
    local label = clock(t) .. (name and name ~= "" and ("  " .. escape(fit(name, 24))) or "")
    local bw = 26 + #label * 9.5
    local x = math.max(bw / 2 + 8, math.min(ui.w - bw / 2 - 8, spring("pill:x", ui.mouse.x, 0.32)))
    local y = BAR_Y - 46
    local layers = {
        shape(rr(x - bw / 2, y, bw, 28, 14), "120F0E", 40),
        text(x, y + 14, 5, 16, "FFFFFF", label, UI, true),
    }
    local th, target = active_thumb()
    if th then
        local px, py = ui.scale, ui.scale
        local tw, th_h = th.width / px, th.height / py
        local bx = math.max(8, math.min(ui.w - tw - 8, x - tw / 2))
        local by = y - 8 - th_h
        if th.loading then
            layers[#layers + 1] = shape(rr(bx - 1, by - 1, tw + 2, th_h + 2, 4), "120F0E", 30)
            layers[#layers + 1] = text(bx + tw / 2, by + th_h / 2, 5, 13, "B8B8BC", "Loading…", UI, false)
        end
        hover_layer.res_x, hover_layer.res_y = ui.w, RES_Y
        hover_layer.data = table.concat(layers, "\n")
        hover_layer:update()
        if ui.thumb_on and ui.thumb_target and ui.thumb_target ~= target then
            clear_thumb()
        end
        mp.commandv("script-message-to", target, "thumb", tostring(t),
            tostring(math.floor(bx * px + 0.5)), tostring(math.floor(by * py + 0.5)))
        ui.thumb_on = true
        ui.thumb_target = target
    else
        clear_thumb()
        hover_layer.res_x, hover_layer.res_y = ui.w, RES_Y
        hover_layer.data = table.concat(layers, "\n")
        hover_layer:update()
    end
end

redraw = function()
    if ui.opacity <= 0 then return end
    local wait = FRAME - (mp.get_time() - last_draw)
    if wait > 0 then
        -- A burst of mouse moves becomes one redraw.
        if not tick then
            tick = mp.add_timeout(wait, function()
                tick = nil
                redraw()
            end)
        end
        return
    end
    last_draw = mp.get_time()
    draw_front()
    draw_hover()
    keep_moving()
    if ui.tab_sync then ui.tab_sync() end
end

-- The skip button: a pill that runs out of the seek bar's end over the time,
-- on Apple's sheet curve. A short taper joins it to the line while the line is
-- there; without it, a plain pill stays in the same place. skip-credits.lua decides when and says what; this draws it.
local tab = { to = 0, from = 0, t0 = -10, dur = 0.5, text = "" }
local tab_layer = mp.create_osd_overlay("ass-events")
tab_layer.z = 5 -- under the bar's hover preview
local tab_ruler = mp.create_osd_overlay("ass-events")
tab_ruler.compute_bounds, tab_ruler.hidden = true, true
local tab_tw = { key = nil, w = 0 }
local TAB_H, TAB_NECK = 34, 16

local function tab_text_width(s)
    local key = tostring(ui.w) .. "\0" .. s
    if tab_tw.key == key then return tab_tw.w end
    tab_ruler.res_x, tab_ruler.res_y = ui.w, 720
    tab_ruler.data = string.format("{\\an7\\pos(0,0)\\fn%s\\fs16\\b1\\bord0\\shad0}%s", "Hanken Grotesk", escape(s))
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

local function tab_path(L, R, cy, hh, m)
    -- The pill, with a short taper out of its left end into the line. One
    -- shape, so the taper can't lag. m = 0 closes it into a plain round end.
    local function mix(a, b) return a + (b - a) * m end
    local k = 0.55
    local x0, y0 = mix(L, L - TAB_NECK - 1), mix(0, BAR_H / 2)
    local c1x, c1y = mix(L, L - TAB_NECK * 0.25), mix(hh * k, BAR_H / 2)
    local c2x, ex = mix(L + hh * (1 - k), L + 1), L + hh
    return string.format("m %.2f %.2f b %.2f %.2f %.2f %.2f %.2f %.2f l %.2f %.2f "
        .. "b %.2f %.2f %.2f %.2f %.2f %.2f b %.2f %.2f %.2f %.2f %.2f %.2f "
        .. "l %.2f %.2f b %.2f %.2f %.2f %.2f %.2f %.2f ",
        x0, cy - y0, c1x, cy - c1y, c2x, cy - hh, ex, cy - hh, R - hh, cy - hh,
        R - hh * (1 - k), cy - hh, R, cy - hh * k, R, cy,
        R, cy + hh * k, R - hh * (1 - k), cy + hh, R - hh, cy + hh,
        ex, cy + hh, c2x, cy + hh, c1x, cy + c1y, x0, cy + y0)
end

local function tab_glue()
    local to = ui.want and 1 or 0
    local g = tab.glue
    local function at()
        return g.from + (g.to - g.from) * apple(math.min(1, (mp.get_time() - g.t0) / 0.3))
    end
    if not g then
        g = { from = to, to = to, t0 = -10 }
        tab.glue = g
    elseif g.to ~= to then
        g.from, g.to, g.t0 = at(), to, mp.get_time()
    end
    return at(), mp.get_time() - g.t0 < 0.3
end

local function tab_arrow() return icon_shape("forward", 16) end

local tab_timer
local function tab_over()
    local h = tab.hit
    return h and ui.mouse.hover ~= false and ui.mouse.x >= h.x and ui.mouse.x <= h.x + h.w
        and ui.mouse.y >= h.y and ui.mouse.y <= h.y + h.h
end

local function tab_draw()
    local v, moving = tab_now()
    local glue, gluing = tab_glue()
    moving = moving or gluing
    if tab.to == 0 and not moving then
        tab.hit = nil
        tab_layer:remove()
        if ui.tab_left ~= nil or ui.tab_v ~= nil then
            ui.tab_left, ui.tab_v = nil, nil
            ui.tab_redraw()
        end
        return false
    end
    local full = tab_text_width(tab.text) + (tab.click and 58 or 36)
    local cy = BAR_Y + BAR_H / 2
    -- The line's end swells and runs on to the right, over the time and the
    -- loaded figure, until it fills their place.
    local hh = BAR_H / 2 + (TAB_H / 2 - BAR_H / 2) * v
    -- x1 - 4: the bar's last stretch stops just short of x1.
    local x1, right = (ui.bar and ui.bar.x1 or ui.w - SIDE - 120) - 4, ui.w - SIDE + TAB_NECK
    local left = math.min(x1, right - full - TAB_NECK)
    -- Where the taper meets the line; a whole unit, as a plain \clip takes.
    local X = math.floor(x1 + (left - x1) * v)
    local L = X + TAB_NECK
    local R = math.max(L + hh * 2, x1 + (right - x1) * v)
    if not moving then L = snap(L) end
    if ui.tab_left ~= X or ui.tab_v ~= v then
        ui.tab_left, ui.tab_v = X, v
        ui.tab_redraw()
    end
    local over = tab.click and tab_over()
    if over ~= tab.over then
        tab.over = over
        mp.commandv("script-message", "anime-hub-skip-hover", over and "1" or "0")
    end
    local base = math.floor(255 * (1 - math.min(1, v / 0.2)))
    local path, ev = tab_path(L, R, cy, hh, glue), {}
    local fill = over and accent() or "F1F3F3"
    local function opa(o) return math.max(0, math.min(255, math.floor(255 - 255 * o * (1 - base / 255) + 0.5))) end
    local function layer(x0, color, a) -- the outline from x0 on
        ev[#ev + 1] = string.format("{\\an7\\pos(0,0)\\clip(m %.3f %d l %.3f %d %.3f %d %.3f %d)\\bord0\\shad0\\1c&H%s&\\1a&H%02X&\\p1}%s{\\p0}",
            x0, cy - 24, R + 2, cy - 24, R + 2, cy + 24, x0, cy + 24, color, a, path)
    end
    if glue > 0.02 then
        -- The taper starts as whatever the bar is where it meets it, then
        -- layers of the pill's colour stack up into the pill. Stacked, not
        -- side by side: edge-to-edge strips leave thin seams between them.
        -- The played colour flows in over a few units, from when the knob
        -- touches the taper: switching at once jumps the whole neck's colour.
        local r0, g0, b0, o0 = bar_look(X - 1, false)
        local head = ui.bar and ui.bar.head
        if head then
            local p = math.max(0, math.min(1, (head - X + BAR_H / 2) / 9))
            p = p * p * (3 - 2 * p)
            local r1, g1, b1, o1 = bar_look(X - 1, true)
            r0, g0, b0, o0 = r0 + (r1 - r0) * p, g0 + (g1 - g0) * p, b0 + (b1 - b0) * p, o0 + (o1 - o0) * p
        end
        -- From the screen pixel where the bar's whole-unit \clip ends (libass
        -- rounds it there): sharing that pixel leaves a faint line.
        local edge = math.floor(ui.bar_cut and ui.bar_cut * ui.scale + 0.5 or X * ui.scale + 0.5) / ui.scale
        layer(edge, string.format("%02X%02X%02X", math.floor(b0 + 0.5), math.floor(g0 + 0.5), math.floor(r0 + 0.5)), opa(o0))
        local x0, x1 = X, L + hh * 0.6
        local n, done = math.max(8, math.min(48, math.ceil((x1 - x0) * ui.scale))), 0
        for i = 1, n do
            local t = i / n
            local k = 1 - (1 - t * t * (3 - 2 * t)) * glue
            if done < 1 then
                layer(x0 + (x1 - x0) * (i - 1) / n, fill, opa(1 - (1 - k) / (1 - done)))
                done = k
            end
        end
    else
        layer(L - 1, fill, base)
    end
    local kb = ui.bar and ui.bar.knob
    if kb and kb.r > 0.1 then
        -- The knob, over the taper: it fades on its way in, gone within the
        -- neck (a slower fade leaves a pale ghost on the played colour).
        local o = math.max(0, math.min(1, (X + 10 - kb.x) / 10))
        o = o * o * (3 - 2 * o)
        o = o * (kb.o or 1)
        if o > 0.01 then ev[#ev + 1] = shape(disc(kb.x, cy, kb.r), "FFFFFF", 255 - 255 * o) end
    end
    local a = math.floor(255 * (1 - math.max(0, math.min(1, (v - 0.5) / 0.5))))
    ev[#ev + 1] = string.format("{\\an4\\pos(%.2f,%.2f)\\clip(%.2f,0,%.2f,720)\\fn%s\\fs16\\b1\\bord0\\shad0\\1c&H17181B&\\1a&H%02X&}%s",
        left + TAB_NECK + 18, cy, L, R, "Hanken Grotesk", a, tab.text)
    if tab.click then
        ev[#ev + 1] = string.format("{\\an7\\pos(%.2f,%.2f)\\clip(%.2f,0,%.2f,720)\\bord0\\shad0\\1c&H17181B&\\1a&H%02X&\\p1}%s{\\p0}",
            snap(right - 30), snap(cy - 8), L, R, a, tab_arrow())
    end
    tab_layer.res_x, tab_layer.res_y, tab_layer.data = ui.w, 720, table.concat(ev, "\n")
    tab_layer:update()
    tab.hit = v > 0.5 and tab.click and { x = L, y = cy - TAB_H / 2, w = R - L, h = TAB_H } or nil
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
    tab_go(tab.label and not ui.menu and 1 or 0)
    if not tab_timer then tab_tick() end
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

-- Showing and hiding ----------------------------------------------------

local fade_timer, hide_timer
local want = false
local fade_anim = { from = 0, to = 0, t0 = -10, dur = 0.24 }

local function rescale_mouse()
    if not ui.raw_mouse then return end
    ui.mouse = { x = ui.raw_mouse.x / ui.scale, y = ui.raw_mouse.y / ui.scale, hover = ui.raw_mouse.hover }
end

local function must_stay()
    return ui.menu or ui.drag_to or ui.slide or ui.menu_drag or mp.get_property_bool("pause")
        or (ui.mouse_active and ui.mouse.hover ~= false and ui.mouse.y >= ZONE_Y - tab_lift())
end

local set_bindings -- defined below

ui.tab_sync = tab_sync
ui.tab_redraw = function() if ui.opacity > 0 then redraw() end end

local function fade()
    fade_timer = nil
    local target, now = want and 1 or 0, mp.get_time()
    ui.want = want
    if fade_anim.to ~= target then
        fade_anim.from, fade_anim.to, fade_anim.t0, fade_anim.dur = ui.opacity, target, now, target == 1 and 0.22 or 0.28
    end
    local k = (now - fade_anim.t0) / fade_anim.dur
    ui.opacity = k >= 1 and target or fade_anim.from + (fade_anim.to - fade_anim.from) * apple(k)
    if ui.opacity <= 0 and target == 0 then
        ui.opacity = 0
        back:remove()
        front:remove()
        hover_layer:remove()
        clear_thumb()
        tab_sync()
        set_bindings()
        return
    end
    draw_back()
    if ui.opacity > 0 then
        last_draw = now
        draw_front()
        draw_hover()
        keep_moving()
        tab_sync()
    end
    if k < 1 then
        fade_timer = mp.add_timeout(FRAME, fade)
    else
        set_bindings()
    end
end

-- Subtitles step up out of the way while the controls show.
local SUB_LIFT = 15
local sub_home, sub_lifted = nil, nil

local function lift_subs(on)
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

local function set_visible(on)
    if not on and hide_timer then hide_timer:kill() hide_timer = nil end
    if want == on and (on or ui.opacity == 0) then return end
    want = on
    ui.want = on
    fade_anim.from, fade_anim.to, fade_anim.t0, fade_anim.dur = ui.opacity, on and 1 or 0, mp.get_time(), on and 0.22 or 0.28
    lift_subs(on)
    if not fade_timer then fade_timer = mp.add_timeout(FRAME, fade) end
end

local function poke()
    set_visible(true)
    if hide_timer then hide_timer:kill() end
    hide_timer = mp.add_timeout(HIDE_AFTER, function()
        hide_timer = nil
        if must_stay() then poke() else set_visible(false) end
    end)
end

-- The mouse -------------------------------------------------------------

local function seek_to(x, exact)
    local t = bar_time(x)
    if t then
        ui.drag_to = t
        if hud_mute then hud_mute("seek", 0.45) end
        mp.commandv("seek", tostring(t), "absolute+" .. (exact and "exact" or "keyframes"))
    end
end

local function set_level(x)
    local s = ui.slider
    local level = math.max(0, math.min(1, (x - s.x) / s.w))
    if hud_mute then hud_mute("volume", 0.35) end
    mp.set_property_number("volume", math.floor(level * (ui.top_volume or 100) + 0.5))
    mp.set_property_bool("mute", false)
end

local function on_press()
    if tab_over() then
        mp.commandv("script-message", "anime-hub-skip-click")
        return
    end
    local mx, my = ui.mouse.x, ui.mouse.y
    local m = ui.menu
    local function in_box(b) return b and mx >= b[1] and mx <= b[1] + b[3] and my >= b[2] and my <= b[2] + b[4] end
    if m and (in_box(m.box) or (m.child and in_box(m.child.box))) then
        for n = #ui.hit, 1, -1 do
            local h = ui.hit[n]
            if h.keep ~= nil and mx >= h.x and mx <= h.x + h.w and my >= h.y and my <= h.y + h.h then
                if h.drag then
                    ui.menu_drag = h.drag
                    h.drag(mx)
                else
                    h.run()
                end
                if not h.keep and ui.menu == m then ui.menu = nil end
                mp.add_timeout(0.05, redraw)
                return
            end
        end
        return
    end
    local b = ui.bar
    if b and my >= BAR_Y - 12 and my <= BAR_Y + BAR_H + 12 and mx >= b.x0 and mx <= b.x1 then
        ui.menu = nil
        seek_to(mx)
        ui.dragging = true
        redraw()
        return
    end
    local s = ui.slider
    if s and math.abs(my - ROW_Y) <= 22 and mx >= s.x - 10 and mx <= s.x + s.w + 10 then
        ui.slide = true
        set_level(mx)
        return
    end
    for i = #ui.hit, 1, -1 do
        local h = ui.hit[i]
        if h.keep == nil and mx >= h.x and mx <= h.x + h.w and my >= h.y and my <= h.y + h.h then
            local had = ui.menu
            h.run()
            if had and ui.menu == had then ui.menu = nil end
            redraw()
            return
        end
    end
    ui.menu = nil
    redraw()
end

local function on_click(event)
    if event.event == "down" or event.event == "press" then
        ui.mouse_active = true
        if ui.opacity > 0 then poke() end
        on_press()
        set_bindings() -- a menu may have opened: its keys work right away
    end
    if event.event == "up" or event.event == "press" then
        if ui.dragging then seek_to(ui.mouse.x, true) end
        ui.dragging, ui.drag_to, ui.slide, ui.menu_drag = false, nil, false, nil
        redraw()
    end
end

local function on_wheel(step)
    ui.mouse_active = true
    poke()
    for n = #ui.hit, 1, -1 do
        local h = ui.hit[n]
        if h.wheel and inside(h.x, h.y, h.w, h.h) then
            h.wheel(step)
            redraw()
            return
        end
    end
    if ui.menu and ui.menu.kind ~= "context" then
        if step < 0 and not ui.menu.more then return end
        ui.menu.top = math.max(0, ui.menu.top - step)
        redraw()
    elseif ui.menu then
        return
    elseif ui.mouse.y >= ZONE_Y then
        if hud_mute then hud_mute("volume", 0.35) end
        mp.commandv("add", "volume", tostring(step * 5))
    end
end

-- The keyboard, while a menu is open.
local function holder()
    local m = ui.menu
    return m and m.in_child and m.child or m
end

local function can_focus(r) return r.run or r.picks or r.slider end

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
    local m = ui.menu
    for i, name in ipairs(TABS[m.kind] or {}) do
        if name == m.tab then
            m.tab = TABS[m.kind][(i - 1 + by) % #TABS[m.kind] + 1]
            m.top, m.focus, m.placed = 0, nil, false
            return
        end
    end
end

local function side(by)
    local m, c = ui.menu, holder()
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

local MENU_KEYS = {
    { "UP", function() move_focus(-1) end },
    { "DOWN", function() move_focus(1) end },
    { "LEFT", function() side(-1) end },
    { "RIGHT", function() side(1) end },
    { "TAB", function() if ui.menu.kind ~= "context" then switch_tab(1) end end },
    { "ENTER", function()
        local m, c = ui.menu, holder()
        local r = c and c.live and c.focus and c.live[c.focus]
        if not r then return end
        if r.sub then return side(1) end
        if r.run then
            r.run()
            if ui.menu == m and not r.stay then ui.menu = nil end
            set_bindings()
        end
    end },
    { "ESC", function()
        local m = ui.menu
        if m.in_child then
            m.in_child, m.open, m.child = false, nil, nil
        else
            ui.menu = nil
        end
        set_bindings()
    end },
}

local bound = false
set_bindings = function()
    -- Only while the mouse is on the controls (or a menu is open), so a click
    -- on the picture still does what the user's input.conf says.
    local on = (ui.opacity > 0 and (ui.menu ~= nil or ui.dragging or ui.slide
        or (ui.mouse.hover ~= false and ui.mouse.y >= ZONE_Y - tab_lift()))) or tab_over() and true or false
    if on ~= bound then
    bound = on
    -- A held button on the controls must not grab the window instead: the
    -- compositor would then keep the mouse's moves from reaching us.
    if on then
        ui.dragging_was = mp.get_property_bool("window-dragging")
        mp.set_property_bool("window-dragging", false)
    elseif ui.dragging_was ~= nil then
        mp.set_property_bool("window-dragging", ui.dragging_was)
    end
    if on then
        mp.add_forced_key_binding("MBTN_LEFT", "hub-ui-click", on_click, { complex = true })
        mp.add_forced_key_binding("MBTN_LEFT_DBL", "hub-ui-double", function() end)
        mp.add_forced_key_binding("WHEEL_UP", "hub-ui-up", function() on_wheel(1) end)
        mp.add_forced_key_binding("WHEEL_DOWN", "hub-ui-down", function() on_wheel(-1) end)
        mp.add_forced_key_binding("MBTN_RIGHT", "hub-ui-right", function()
            if ui.menu then
                ui.menu = nil
                set_bindings()
                redraw()
            end
        end)
    else
        for _, name in ipairs({ "hub-ui-click", "hub-ui-double", "hub-ui-up", "hub-ui-down", "hub-ui-right" }) do
            mp.remove_key_binding(name)
        end
    end
    end
    local keys = ui.menu ~= nil
    if keys ~= ui.keys_bound then
        ui.keys_bound = keys
        for _, k in ipairs(MENU_KEYS) do
            if keys then
                mp.add_forced_key_binding(k[1], "hub-ui-key-" .. k[1], function()
                    if ui.menu then
                        k[2]()
                        redraw()
                    end
                end, { repeatable = true })
            else
                mp.remove_key_binding("hub-ui-key-" .. k[1])
            end
        end
    end
end

mp.observe_property("mouse-pos", "native", function(_, m)
    if type(m) ~= "table" or not m.x then return end
    local prev_raw = ui.raw_mouse
    local prev_hover = ui.mouse.hover
    local hover = m.hover ~= false
    local raw_moved = prev_raw ~= nil and (m.x ~= prev_raw.x or m.y ~= prev_raw.y)
    ui.raw_mouse = { x = m.x, y = m.y, hover = m.hover }
    local x, y = m.x / ui.scale, m.y / ui.scale
    local moved = x ~= ui.mouse.x or y ~= ui.mouse.y
    ui.mouse = { x = x, y = y, hover = m.hover }
    if hover then
        -- First hover on a new window is the window appearing under a resting
        -- cursor, not the user moving onto the controls.
        if ui.had_hover and (raw_moved or not prev_hover) then
            ui.mouse_active = true
        end
        ui.had_hover = true
    end
    if not hover and not must_stay() then
        set_visible(false)
    elseif hover and (moved or (ui.mouse_active and not prev_hover)) then
        poke()
    end
    if ui.dragging then seek_to(x) end
    if ui.slide then set_level(x) end
    if ui.menu_drag then ui.menu_drag(x) end
    set_bindings()
    if hover and moved then tab_wake() end
    if not tab_timer then tab_draw() end
    if moved and ui.menu then
        ui.menu.kbd, ui.menu.in_child = false, false
        if ui.menu.child then ui.menu.child.kbd = false end
    end
    if moved then redraw() end
end)

-- What mpv tells us -----------------------------------------------------

local hud_on_resize, hud_on_pos, hud_reset -- defined below

mp.observe_property("osd-dimensions", "native", function(_, d)
    if type(d) ~= "table" or not d.h or d.h <= 0 then return end
    ui.w, ui.scale = math.floor(RES_Y * d.w / d.h), d.h / RES_Y
    rescale_mouse()
    set_bindings()
    if not tab_timer then tab_draw() end
    if hud_on_resize then hud_on_resize() end
    if ui.opacity > 0 then
        draw_back()
        redraw()
    end
end)

local last_second = nil
mp.observe_property("time-pos", "number", function(_, t)
    if hud_on_pos then hud_on_pos(t) end
    local second = t and math.floor(t)
    if second == last_second then return end
    last_second = second
    redraw()
end)

mp.observe_property("pause", "bool", function(_, paused)
    if paused or (want and not hide_timer) then poke() end
    redraw()
end)

for _, name in ipairs({ "volume", "mute", "track-list", "chapter-list", "duration", "fullscreen", "speed", "sub-delay", "audio-delay" }) do
    mp.observe_property(name, "native", function() redraw() end)
end

-- The right-click menu (Settings → Player → Right click, in player-mouse.lua).
local function context_rows()
    local function list(tab) return function() ui.menu = { kind = "list", tab = tab, top = 0 } end end
    local function opens(i) return function() ui.menu.open, ui.menu.child = i, { top = 0 } end end
    local paused = mp.get_property_bool("pause")
    return {
        { icon = paused and "play" or "pause", label = paused and "Play" or "Pause", key = key_of("pause", "Space"), run = function() mp.commandv("cycle", "pause") end },
        { icon = "subs", label = "Subtitles", sub = CONTENT.Subtitles, run = opens(2), stay = true },
        { icon = "audio", label = "Audio", sub = CONTENT.Audio, run = opens(3), stay = true },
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
    if ui.menu then ui.menu = nil
    elseif at == "mouse" then
        ui.menu = { kind = "context", x = ui.mouse.x, y = ui.mouse.y, rows = context_rows, top = 0 }
    else
        ui.menu = { kind = "context", x = ui.w / 2 - 120, y = RES_Y / 2 - 160, rows = context_rows, top = 0, kbd = true, focus = 1 }
    end
    set_bindings()
    redraw()
end)

mp.register_script_message("anime-hub-switch", function(raw)
    local data = utils.parse_json(raw or "")
    if type(data) == "table" and data.state ~= "loading" then
        ui.audio_want = nil
        if ui.audio_paused then  -- no switch after all: carry on
            ui.audio_paused = nil
            mp.set_property_native("pause", false)
        end
        redraw()
    end
end)

mp.register_script_message("anime-hub-info", function(raw)
    local data = utils.parse_json(raw or "")
    if type(data) == "table" then
        info = data
        if type(data.sleep) == "table" and type(data.sleep.left) == "number" then
            ui.sleep_minutes, ui.sleep_end = data.sleep.minutes, mp.get_time() + data.sleep.left
        end
        redraw()
    end
end)

mp.register_script_message("anime-hub-segments", function(raw)
    mp.commandv("script-message", "anime-hub-skip-look") -- before any button is due
    local data = utils.parse_json(raw or "")
    segments = {}
    if type(data) ~= "table" or data.marks ~= true or type(data.segments) ~= "table" then return end
    for _, s in ipairs(data.segments) do
        if type(s) == "table" and type(s.start) == "number" and type(s["end"]) == "number" then
            segments[#segments + 1] = { kind = s.kind, start = s.start, stop = s["end"] }
        end
    end
    redraw()
end)

mp.observe_property("demuxer-cache-state", "native", function(_, c)
    ui.loaded = type(c) == "table" and c["seekable-ranges"] or nil
    local ahead = type(c) == "table" and c["cache-duration"] or nil
    local shown = ahead and math.floor(ahead)
    if shown ~= ui.ahead then
        ui.ahead = shown
        if mp.get_property_bool("pause") then redraw() end -- playing, the clock's tick shows it
    end
end)

mp.register_script_message("anime-hub-thumb-info", function(raw)
    hub_thumb = utils.parse_json(raw or "")
    if ui.opacity > 0 then redraw() end
end)

mp.register_script_message("anime-hub-easyread", function(raw)
    local data = utils.parse_json(raw or "")
    if type(data) == "table" then
        ui.easy_read = { on = data.on == true, anchors = data.anchors or (ui.easy_read and ui.easy_read.anchors) or "bigger" }
        if hud_mute then hud_mute("sub-vis", 0.35) end
        if ui.opacity > 0 then redraw() end
    end
end)

mp.register_script_message("thumbfast-info", function(raw)
    thumb = utils.parse_json(raw or "")
end)

mp.register_event("start-file", function()
    clear_thumb()
    info, segments, ui.menu = {}, {}, nil
    if hud_reset then hud_reset() end
end)

mp.register_event("file-loaded", function()
    -- Skins built on mpv's own OSC (ModernZ among them) step aside for us;
    -- player-thumb.lua (or thumbfast, if present) says what it can do.
    mp.commandv("script-message", "osc-visibility", "never", "no-osd")
    mp.commandv("script-message", "anime-hub-skip-look")
    mp.commandv("script-message", "anime-hub-thumb-query")
    mp.commandv("script-message-to", "thumbfast", "thumbfast-info")
    if hud_reset then hud_reset() end
    poke()
end)

back = mp.create_osd_overlay("ass-events")
front = mp.create_osd_overlay("ass-events")
hover_layer = mp.create_osd_overlay("ass-events")
back.z, front.z, hover_layer.z = -10, 0, 10

-- Hotkey confirmation HUD (TODO 315): Float uses frameless floating type +
-- soft shadows at top-center for speed/volume/tracks, and left/right
-- directional echoes for skips. Replaces mpv's raw OSD text when osd-level=1.
local hud_layer = mp.create_osd_overlay("ass-events")
hud_layer.z = 25
if mp.get_property_number("osd-level") == 1 then
    mp.set_property_number("osd-level", 0)
end
mp.set_property_bool("user-data/anime-hub/hud", true)

local HUD_HOLD, HUD_SEEK_HOLD = 1.15, 1.0
local HUD_BAD = "8F8AEF" -- soft rose (--bad) for muted
local hud = {
    active = false, want = false, kind = nil, icon = nil, title = "", sub = nil,
    dir = 1, seek_sum = 0, seek_at = -10, seek_msg_at = -10,
    vis = { x = 0, v = 0 }, kick = { x = 0, v = 0 },
    wave1 = { x = 0, v = 0 }, wave2 = { x = 0, v = 0 },
    fill = { x = 0, v = 0 }, fill_target = 0,
    needle = { x = 0.5, v = 0 }, needle_target = 0.5,
    ring_t = 1, last_t = nil,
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
            local label = t.lang and LANGS[t.lang:lower()] or t.lang or ("Track " .. t.id)
            if t.title and t.title ~= "" then label = t.lang and (label .. " · " .. t.title) or t.title end
            return fit(label, 28)
        end
    end
    return nil
end

local function hud_fade(base, show)
    return string.format("%02X", math.max(0, math.min(255, math.floor(255 - (255 - base) * show + 0.5))))
end

local function hud_shape(path, color, base, show, extra)
    return string.format("{\\an7\\pos(0,0)\\bord0\\shad0\\1c&H%s&\\1a&H%s&%s\\p1}%s{\\p0}",
        color, hud_fade(base, show), extra or "", path)
end

local function hud_icon(ev, name, cx, cy, size, color, show, glow, base)
    local p = icon_shape(name, size)
    local ix, iy = cx - size / 2, cy - size / 2
    if glow then
        ev[#ev + 1] = hud_shape(rr(cx - size * 0.72, cy - size * 0.72, size * 1.44, size * 1.44, size * 0.72),
            color, 0xC6, show, "\\blur10")
    end
    ev[#ev + 1] = string.format("{\\an7\\pos(%.2f,%.2f)\\bord0\\shad0\\blur4\\1c&H000000&\\1a&H%s&\\p1}%s{\\p0}",
        ix, iy + 1.4, hud_fade(math.max(0x78, base or 0), show), p)
    ev[#ev + 1] = string.format("{\\an7\\pos(%.2f,%.2f)\\bord0\\shad0\\1c&H%s&\\1a&H%s&\\p1}%s{\\p0}",
        ix, iy, color, hud_fade(base or 0, show), p)
end

local function hud_speed_icon(ev, cx, cy, size, frac, color, show)
    -- Live speedometer: arc + spring-rotated needle matching current speed.
    hud_icon(ev, "speed_arc", cx, cy, size, color, show, true)
    local px, py = cx, cy + 2.5 * size / 24
    local a = math.rad(165 + 210 * math.max(0, math.min(1, frac)))
    local len = 6.2 * size / 24
    local tx, ty = px + math.cos(a) * len, py + math.sin(a) * len
    local w = 2.0 * size / 24
    local r = w / 2
    local deg = math.deg(a)
    local pts = {}
    arc(tx, ty, r, deg - 90, deg + 90, pts, 8)
    arc(px, py, r, deg + 90, deg + 270, pts, 8)
    local needle = poly(pts)
    ev[#ev + 1] = hud_shape(needle, "000000", 0x80, show, "\\blur3")
    ev[#ev + 1] = hud_shape(needle, color, 0, show)
end

local function hud_text(x, y, an, size, color, s, bold, show, base, extra)
    local a = hud_fade(base or 0, show)
    local ba = hud_fade(math.max(175, base or 0), show)
    local sa = hud_fade(math.max(96, base or 0), show)
    return string.format("{\\an%d\\pos(%.2f,%.2f)\\fn%s\\fs%d\\b%d%s\\bord0.5\\shad1.6\\blur0.7\\3c&H000000&\\3a&H%s&\\4c&H000000&\\4a&H%s&\\1c&H%s&\\1a&H%s&}%s",
        an, x, y, UI, size, bold and 1 or 0, extra or "", ba, sa, color, a, (escape(s)))
end

local function hud_draw()
    if not hud.active then
        hud_layer:remove()
        return false
    end
    local now = mp.get_time()
    local dt = hud.last_t and (now - hud.last_t) or FRAME
    hud.last_t = now

    local vis_target = hud.want and 1 or 0
    local moving = hud_spring(hud.vis, vis_target, hud.want and 260 or 185, hud.want and 28 or 25, dt)
    if hud_spring(hud.kick, 0, 290, 21, dt) then moving = true end
    if hud_spring(hud.wave1, 0, 260, 20, dt) then moving = true end
    if hud_spring(hud.wave2, 0, 210, 18, dt) then moving = true end
    if hud_spring(hud.fill, hud.fill_target, 270, 25, dt) then moving = true end
    if hud_spring(hud.needle, hud.needle_target, 260, 21, dt) then moving = true end
    if hud.ring_t < 1 then
        hud.ring_t = math.min(1, hud.ring_t + dt / 0.44)
        if hud.ring_t < 1 then moving = true end
    end

    local show = math.max(0, math.min(1, hud.vis.x))
    if not hud.want and show < 0.008 then
        hud.active, hud.last_t = false, nil
        hud.vis.x, hud.vis.v = 0, 0
        hud_layer:remove()
        return false
    end

    local ev = {}
    local pop = math.max(-0.04, math.min(0.14, hud.kick.x))

    if hud.kind == "seek" then
        local dir = hud.dir >= 0 and 1 or -1
        local cx = dir > 0 and ui.w * 0.79 or ui.w * 0.21
        local cy = 350
        local slide = dir * (1 - show) * (hud.want and -18 or 12)
        local x0 = cx + slide
        -- Expanding soft accent ripple (like Soft's click ripples) instead of a dark blob.
        if hud.ring_t < 1 then
            local rk = 1 - (1 - hud.ring_t) ^ 3
            local rr_a = math.floor(105 + 150 * hud.ring_t)
            ev[#ev + 1] = hud_shape(ring(x0, cy - 20, 16 + 34 * rk, 2.2 * (1 - hud.ring_t) + 0.4),
                accent(), rr_a, show, "\\blur4")
        end
        -- Staggered directional chevron wave: rear chevron kicks, front chevron leads.
        local cname = dir > 0 and "chev_r" or "chev_l"
        local w1 = math.max(-0.5, math.min(1.5, hud.wave1.x))
        local w2 = math.max(-0.5, math.min(1.5, hud.wave2.x))
        local rear_x = x0 - dir * 5.5 + dir * 9 * w1
        local lead_x = x0 + dir * 5.5 + dir * 13 * w2
        local lead_col = mix(accent(), "FFFFFF", math.max(0, math.min(0.65, w2 * 0.75)))
        hud_icon(ev, cname, rear_x, cy - 21, 26, accent(), show, false, math.floor(50 * (1 - math.min(1, math.max(0, w1)))))
        hud_icon(ev, cname, lead_x, cy - 21, 26, lead_col, show, true, 0)

        local sc = (0.94 + 0.06 * show + 0.07 * pop) * 100
        local tag = string.format("\\fscx%.1f\\fscy%.1f", sc, sc)
        ev[#ev + 1] = hud_text(x0, cy + 8, 5, 30, "FFFFFF", hud.title, true, show, 0, tag)
        if hud.sub and hud.sub ~= "" then
            ev[#ev + 1] = hud_text(x0, cy + 34, 5, 15, "E1E4E4", hud.sub, false, show, 0x26)
        end
    else
        local cx = ui.w / 2
        local lift = (1 - show) * (hud.want and -14 or -10) - 2.5 * pop
        local y = 40 + lift
        local has_bar = hud.kind == "speed" or hud.kind == "volume"
        local isize = has_bar and 24 or 21
        local tsize = has_bar and 30 or 22
        local gap = 11
        local title_w = measure_text(hud.title, tsize, true)
        local sub_txt = hud.sub and hud.sub ~= "" and (" · " .. hud.sub) or nil
        local sub_w = sub_txt and measure_text(sub_txt, tsize - 3, false) or 0
        local total_w = isize + gap + title_w + sub_w

        -- Full-width feathered top-edge cinema shadow (matches Soft's draw_back,
        -- zero oval blotch over bright skies).
        ev[#ev + 1] = hud_shape(rr(-60, -110, ui.w + 120, 178, 0), "000000", 156, show, "\\blur48")

        local left_x = cx - total_w / 2
        local ic_col = hud.muted and HUD_BAD or accent()
        if hud.kind == "speed" then
            hud_speed_icon(ev, left_x + isize / 2, y, isize, hud.needle.x, ic_col, show)
        else
            hud_icon(ev, hud.icon or "speed", left_x + isize / 2, y, isize, ic_col, show, true)
        end
        local sc = (0.95 + 0.05 * show + 0.06 * pop) * 100
        local tag = string.format("\\fscx%.1f\\fscy%.1f", sc, sc)
        ev[#ev + 1] = hud_text(left_x + isize + gap, y, 4, tsize, "FFFFFF", hud.title, true, show, 0, tag)
        if sub_txt then
            ev[#ev + 1] = hud_text(left_x + isize + gap + title_w, y + 1, 4, tsize - 3, "E1E4E4", sub_txt, false, show, 0x24)
        end

        if has_bar then
            local bw, bh = 152, 5
            local bx, by = cx - bw / 2, y + 26
            ev[#ev + 1] = hud_shape(rr(bx, by + 1, bw, bh, bh / 2), "000000", 0x90, show, "\\blur5")
            ev[#ev + 1] = hud_shape(rr(bx, by, bw, bh, bh / 2), "FFFFFF", 0xC4, show)
            local f = math.max(0, math.min(1, hud.fill.x))
            local tip_x = bx + bw * f
            local tip_accent = hud.fill_accent or (hud.split and f > hud.split)
            if hud.notch and math.abs(f - hud.notch) > 0.035 then
                local nx = snap(bx + bw * hud.notch)
                ev[#ev + 1] = hud_shape(rr(nx - 0.75, by - 1, 1.5, bh + 2, 0.75), "FFFFFF", 0x70, show)
            end
            if f > 0.01 then
                local bar = rr(bx, by, math.max(bh, bw * f), bh, bh / 2)
                if hud.split and f > hud.split then
                    local sx = snap(bx + bw * hud.split)
                    ev[#ev + 1] = hud_shape(bar, "FFFFFF", 0, show, string.format("\\clip(%.2f,0,%.2f,720)", bx - 2, sx))
                    ev[#ev + 1] = hud_shape(bar, accent(), 0, show, string.format("\\clip(%.2f,0,%.2f,720)", sx, bx + bw + 2))
                else
                    ev[#ev + 1] = hud_shape(bar, hud.fill_accent and accent() or "FFFFFF", 0, show)
                end
                -- Soft's signature luminous glow + crisp playhead dot at the live tip.
                local glow_col = hud.muted and HUD_BAD or (tip_accent and accent() or "FFFFFF")
                ev[#ev + 1] = hud_shape(rr(tip_x - 11, by + bh / 2 - 11, 22, 22, 11), glow_col, 0x9E, show, "\\blur9")
                local dot_r = 3.5 + 1.0 * math.max(0, pop)
                ev[#ev + 1] = hud_shape(rr(tip_x - dot_r, by + bh / 2 - dot_r, dot_r * 2, dot_r * 2, dot_r),
                    tip_accent and accent() or "FFFFFF", 0, show)
            end
        end
    end

    hud_layer.res_x, hud_layer.res_y, hud_layer.data = ui.w, RES_Y, table.concat(ev, "\n")
    hud_layer:update()
    return moving
end

local function hud_tick()
    hud_timer = nil
    if hud_draw() then
        hud_timer = mp.add_timeout(FRAME, hud_tick)
    end
end

local function hud_open(kind, hold)
    local switching = hud.active and hud.kind ~= kind
    if switching and (hud.kind == "seek" or kind == "seek") then
        hud.vis.x, hud.vis.v = 0, 0
    end
    hud.active, hud.want, hud.kind = true, true, kind
    hud.kick.v = hud.kick.v + 9.5
    if kind == "seek" then
        hud.wave1.v = hud.wave1.v + 12
        hud.wave2.v = hud.wave2.v + 17
        hud.ring_t = 0
    end
    if not hud.last_t then hud.last_t = mp.get_time() - FRAME end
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
    hud.icon = (muted or eff <= 0) and "muted" or eff < 50 and "quiet" or "volume"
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
    local name = type(item.title) == "string" and item.title ~= "" and fit(item.title, 28) or ("Chapter " .. (ch + 1))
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
    hud.active, hud.want, hud.last_t, hud.ring_t = false, false, nil, 1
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
    if ui.slide or hud_is_muted("volume") then return end
    hud_show_volume()
end)

mp.observe_property("mute", "bool", function(_, v)
    local prev = hud.prev.mute
    hud.prev.mute = v
    if mp.get_time() < hud.ready_at or prev == nil or v == prev then return end
    if ui.slide or hud_is_muted("volume") then return end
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
    local er = ui.easy_read or (type(info.easy_read) == "table" and info.easy_read)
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
    if not v or v == "no" then hud_show_msg("audio", "Audio", "Off")
    else hud_show_msg("audio", "Audio", track_label("audio") or ("Track " .. v)) end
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
    if now < hud.ready_at or ui.dragging or ui.drag_to or hud_is_muted("seek") then return end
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
