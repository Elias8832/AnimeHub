-- Anime Hub: what Settings → Player says about the mouse on the picture and
-- keys (Decisions 53, 74), and the close button. Loaded beside
-- every player look. Plain bindings, so the user's input.conf still wins,
-- unless Who wins says "These settings"; "own" binds nothing.
local utils = require "mp.utils"

local function quit()
    -- An online episode stays ready for a while (keep-ready.lua).
    if mp.get_property_bool("user-data/anime-hub/keeps") then
        mp.commandv("script-message", "anime-hub-close")
    else
        mp.commandv("quit")
    end
end

-- Every jump lands on the exact second, mpv's own keys included. mpv's default
-- jumps to a keyframe before it, but an online episode's separate sound track
-- jumps to the second itself: no sound until the picture caught up (TODO 371).
-- hr-seek in mpv.conf stays the user's.
if mp.get_property("hr-seek") == "default" then mp.set_property("hr-seek", "yes") end

-- Settings → Player → Who wins: "settings" binds forced, over input.conf.
local priority = "config"
local step = "10" -- Settings → Player → Skip length, in seconds
local function bind(key, name, fn, opts)
    if priority == "settings" then
        mp.add_forced_key_binding(key, name, fn, opts)
    else
        mp.add_key_binding(key, name, fn, opts)
    end
end

-- Click, Double-click, Right click and Right double-click share one list.
-- "own" binds nothing; "off" binds nothing to do, over mpv's own.
local CLICKS = {
    menu = function() mp.commandv("script-message", "anime-hub-menu", "mouse") end,
    pause = function() mp.commandv("cycle", "pause") end,
    fullscreen = function() mp.commandv("cycle", "fullscreen") end,
    off = function() end,
}
local BUTTONS = { { "MBTN_LEFT_DBL", "double", "own" },
    { "MBTN_RIGHT", "right", "menu" }, { "MBTN_RIGHT_DBL", "right_double", "own" } }
local click_fs, click_win = "own", "own"
local click_bound = { name = nil, action = nil, priority = nil }
local sync_dragging -- defined below

local function bind_click()
    local fs = mp.get_property_bool("fullscreen")
    local action = fs and click_fs or click_win
    local fn = CLICKS[action]
    local name = fn and (click_fs == click_win and "hub-click" or (fs and "hub-click-fs" or "hub-click-win")) or nil
    if name == click_bound.name and action == click_bound.action and priority == click_bound.priority then
        return
    end
    for _, old in ipairs({ "hub-click", "hub-click-fs", "hub-click-win" }) do
        mp.remove_key_binding(old)
    end
    if name and fn then bind("MBTN_LEFT", name, fn) end
    click_bound = { name = name, action = action, priority = priority }
end

local function bind_buttons(prefs)
    click_fs = prefs.click or "own"
    click_win = prefs.click_windowed or click_fs
    bind_click()
    for _, b in ipairs(BUTTONS) do
        local name = "hub-" .. b[2]
        mp.remove_key_binding(name)
        local fn = CLICKS[prefs[b[2]] or b[3]]
        if fn then bind(b[1], name, fn) end
    end
end
-- Before the hub has said anything: right click opens the menu.
bind_buttons({})

local function hud_notify(...)
    if mp.get_property_bool("user-data/anime-hub/hud") then
        mp.commandv("script-message", "anime-hub-hud", ...)
    end
end

local function apply(prefs)
    priority = prefs.priority == "settings" and "settings" or "config"
    step = tostring(tonumber(prefs.skip) or 10)
    bind_buttons(prefs)
    if sync_dragging then sync_dragging() end
    for _, name in ipairs({ "hub-wheel-up", "hub-wheel-down" }) do
        mp.remove_key_binding(name)
    end
    if prefs.wheel == "volume" then
        bind("WHEEL_UP", "hub-wheel-up", function()
            mp.commandv("osd-auto", "add", "volume", "5")
            hud_notify("volume")
        end)
        bind("WHEEL_DOWN", "hub-wheel-down", function()
            mp.commandv("osd-auto", "add", "volume", "-5")
            hud_notify("volume")
        end)
    elseif prefs.wheel == "seek" then
        bind("WHEEL_UP", "hub-wheel-up", function()
            hud_notify("seek", step)
            mp.commandv("osd-auto", "seek", step, "relative+exact")
        end)
        bind("WHEEL_DOWN", "hub-wheel-down", function()
            hud_notify("seek", "-" .. step)
            mp.commandv("osd-auto", "seek", "-" .. step, "relative+exact")
        end)
    end
end

-- Settings → mpv → Keys: only the keys the user moved, as plain bindings
-- (input.conf still wins). Each matches what mpv's own default key does,
-- except Back and Forward: they jump by the skip length, so their keys are
-- bound even when not moved (a plain ← in mpv would still go 5 s).
local ACTIONS = {
    pause = { "cycle", "pause" }, back = { "seek", "-" }, forward = { "seek", "" },
    vol_up = { "add", "volume", "2" }, vol_down = { "add", "volume", "-2" }, mute = { "cycle", "mute" },
    fullscreen = { "cycle", "fullscreen" }, subs = { "cycle", "sub" }, audio = { "cycle", "audio" },
    speed_up = { "multiply", "speed", "1.1" }, speed_down = { "multiply", "speed", "0.9090909" },
    screenshot = { "screenshot" }, menu = { "script-message", "anime-hub-menu" }, quit = quit,
    -- TODO 296: the rest of mpv's own keys, and fixed 5 s / 10 s jumps beside Skip.
    frame_next = { "frame-step" }, frame_back = { "frame-back-step" }, speed_reset = { "set", "speed", "1" },
    back_1 = { "seek", "-1", "relative+exact" }, forward_1 = { "seek", "1", "relative+exact" },
    back_5 = { "seek", "-5" }, forward_5 = { "seek", "5" },
    back_10 = { "seek", "-10" }, forward_10 = { "seek", "10" },
    back_60 = { "seek", "-60" }, forward_60 = { "seek", "60" },
    chapter_prev = { "add", "chapter", "-1" }, chapter_next = { "add", "chapter", "1" },
    start = { "seek", "0", "absolute" }, subs_toggle = { "cycle", "sub-visibility" },
    easy_read = { "script-message", "anime-hub-easyread-toggle" },
    -- Opening/ending skip and finish go to skip-credits.lua, as its button and Enter do.
    skip = { "script-message", "anime-hub-skip-click" }, finish = { "script-message", "anime-hub-finish" },
}
for n = 1, 9 do ACTIONS["pct_" .. n .. "0"] = { "seek", tostring(n * 10), "absolute-percent" } end

-- Previous/next episode: the season's list the hub sends (anime-hub-info),
-- switched like a pick in the Episodes list, so nothing is marked watched.
local season = { episodes = {}, current = nil }
local function step_episode(d)
    for i, e in ipairs(season.episodes) do
        if e.id == season.current then
            local to = season.episodes[i + d]
            if to then mp.commandv("script-message", "anime-hub-go", tostring(to.id))
            elseif mp.get_property_bool("user-data/anime-hub/hud") then
                mp.commandv("script-message", "anime-hub-hud", "msg", "next", d > 0 and "Last episode" or "First episode")
            else mp.osd_message(d > 0 and "This is the season's last episode" or "This is the season's first episode") end
            return
        end
    end
end
ACTIONS.next_ep = function() step_episode(1) end
ACTIONS.prev_ep = function() step_episode(-1) end
local REPEATS = { back = true, forward = true, vol_up = true, vol_down = true, speed_up = true, speed_down = true,
    frame_next = true, frame_back = true, back_1 = true, forward_1 = true, back_5 = true, forward_5 = true,
    back_10 = true, forward_10 = true,
    back_60 = true, forward_60 = true }
local key_names = {}
local unpack_ = table.unpack or unpack

local function apply_keys(keys)
    for _, name in ipairs(key_names) do mp.remove_key_binding(name) end
    key_names = {}
    if type(keys) ~= "table" then return end
    for _, key in ipairs(type(keys.free) == "table" and keys.free or {}) do
        local name = "hub-free-" .. #key_names
        bind(key, name, function() end)
        key_names[#key_names + 1] = name
    end
    -- Skip back/forward follow the skip length (TODO 298), so their first
    -- keys are bound even when not moved (a plain ← in mpv would go 5 s).
    local first = {}
    for action, key in pairs(type(keys.bind) == "table" and keys.bind or {}) do first[action] = key end
    local all = type(keys.all) == "table" and keys.all or {}
    for _, action in ipairs({ "back", "forward" }) do
        if first[action] == nil then first[action] = all[action] end
    end
    for slot, set in ipairs({ first, type(keys.bind2) == "table" and keys.bind2 or {} }) do
        for action, key in pairs(set) do
            local cmd = ACTIONS[action]
            if cmd and type(key) == "string" and key ~= "" then
                local name = "hub-key" .. (slot == 2 and "2-" or "-") .. action
                if action == "back" or action == "forward" then
                    cmd = { "seek", cmd[2] .. step }
                end
                -- mp.commandv defaults to no-osd; input.conf defaults to osd-auto,
                -- so moved keys (speed, volume, mute, subs, etc.) need osd-auto
                -- to match mpv's own OSD feedback when no custom HUD is loaded,
                -- and send exact HUD hints when Float/Dock owns the HUD.
                local fn
                if type(cmd) == "function" then
                    fn = cmd
                elseif cmd[1] == "script-message" then
                    fn = function() mp.commandv(unpack_(cmd)) end
                else
                    local act, c = action, cmd
                    fn = function()
                        if act == "back" or act == "forward" or act:match("^back_%d+$") or act:match("^forward_%d+$") then
                            hud_notify("seek", c[2])
                            mp.commandv("osd-auto", unpack_(c))
                        elseif act == "start" then
                            hud_notify("jump", "Start")
                            mp.commandv("osd-auto", unpack_(c))
                        elseif act:match("^pct_%d+$") then
                            hud_notify("jump", c[2] .. "%")
                            mp.commandv("osd-auto", unpack_(c))
                        elseif act == "chapter_prev" or act == "chapter_next" then
                            hud_notify("chapter")
                            mp.commandv("osd-auto", unpack_(c))
                        else
                            mp.commandv("osd-auto", unpack_(c))
                            if act == "speed_up" or act == "speed_down" or act == "speed_reset" then
                                hud_notify("speed")
                            elseif act == "vol_up" or act == "vol_down" then
                                hud_notify("volume")
                            elseif act == "screenshot" then
                                hud_notify("msg", "shot", "Screenshot saved")
                            end
                        end
                    end
                end
                bind(key, name, fn, { repeatable = REPEATS[action] or false })
                key_names[#key_names + 1] = name
            end
        end
    end
end

mp.register_script_message("anime-hub-info", function(raw)
    local data = utils.parse_json(raw or "")
    if type(data) == "table" and type(data.episodes) == "table" then
        season.episodes, season.current = data.episodes, data.current
    end
    if type(data) == "table" and type(data.prefs) == "table" then
        apply(data.prefs)
        apply_keys(data.prefs.keys)
    end
end)

-- The close button: resting the mouse in the top right corner brings one up,
-- fullscreen or in a window (many Linux desktops give mpv no title bar).
local ZONE, HIT, INSET, FRAME = 110, 56, 22, 0.008
local close = { v = 0, from = 0, to = 0, t0 = -10, dur = 0.26, hot = 0 }
local layer = mp.create_osd_overlay("ass-events")
layer.z = 30
local screen = { w = 1280, scale = 1, x = 0, y = 0, hover = false, raw_x = nil, raw_y = nil }
local timer

-- All of it grows with the window, but never gets smaller than it is at 720p:
-- a small window would leave an X too tiny to see or hit.
local function unit() return math.max(1, 1 / screen.scale) end

local function curve_x(t) return 3 * (1 - t) ^ 2 * t * 0.32 + t ^ 3 end
local function curve_y(t) return 3 * (1 - t) ^ 2 * t * 0.72 + 3 * (1 - t) * t ^ 2 + t ^ 3 end

local function apple(x)
    -- cubic-bezier(.32, .72, 0, 1), as the skip button moves
    local lo, hi = 0, 1
    for _ = 1, 14 do
        local mid = (lo + hi) / 2
        if curve_x(mid) < x then lo = mid else hi = mid end
    end
    return curve_y((lo + hi) / 2)
end

local function now_at()
    local k = math.min(1, (mp.get_time() - close.t0) / close.dur)
    return k >= 1 and close.to or close.from + (close.to - close.from) * apple(k), k < 1
end

local function cross(cx, cy, r, t)
    -- Two strokes, each a thin box on the diagonal.
    local a, b = r * 0.7071, t * 0.7071 / 2
    local function stroke(ax, ay, bx, by, ex, ey, fx, fy)
        return string.format("m %.2f %.2f l %.2f %.2f l %.2f %.2f l %.2f %.2f ",
            cx + ax, cy + ay, cx + bx, cy + by, cx + ex, cy + ey, cx + fx, cy + fy)
    end
    -- Both wind the same way, or their crossing would cancel out.
    return stroke(-a - b, -a + b, -a + b, -a - b, a + b, a - b, a - b, a + b)
        .. stroke(a - b, -a - b, a + b, -a + b, -a + b, a + b, -a - b, a - b)
end

local function draw(v)
    -- Only the X, tucked into the corner: a soft shadow keeps it readable.
    local u = unit()
    local s = u * (0.8 + 0.2 * v) * (1 + 0.15 * close.hot)
    local function see(a) return math.floor(255 - (255 - a) * v + 0.5) end
    layer.res_x, layer.res_y = screen.w, 720
    layer.data = string.format("{\\an7\\pos(0,0)\\bord1\\shad0\\blur2\\1c&HFFFFFF&\\3c&H000000&\\1a&H%02X&\\3a&H%02X&\\p1}%s{\\p0}",
        see(0x40 * (1 - close.hot)), see(0x70), cross(screen.w - INSET * u, INSET * u, 10 * s, 2.4 * u))
    layer:update()
end

local function over()
    -- The whole corner counts: throw the mouse at it and you are on the X.
    local reach = HIT * unit()
    return close.to == 1 and screen.x >= screen.w - reach and screen.y <= reach
end

local bound = false

local function tick()
    timer = nil
    local v, moving = now_at()
    local hot = over() and 1 or 0
    if math.abs(hot - close.hot) < 0.01 then close.hot = hot else
        close.hot, moving = close.hot + (hot - close.hot) * 0.2, true
    end
    if v <= 0 and close.to == 0 then
        layer:remove()
        return
    end
    draw(v)
    if moving then timer = mp.add_timeout(FRAME, tick) end
end

local function update()
    local zone = ZONE * unit()
    local want = screen.hover and screen.x >= screen.w - zone and screen.y <= zone and 1 or 0
    if want ~= close.to then
        close.from, close.to, close.t0, close.dur = (now_at()), want, mp.get_time(), want == 1 and 0.26 or 0.2
    end
    if over() ~= bound then
        bound = over()
        if bound then
            mp.add_forced_key_binding("MBTN_LEFT", "hub-close", quit)
        else
            mp.remove_key_binding("hub-close")
        end
        sync_dragging()
    end
    if not timer then tick() end
end

-- mpv cancels MBTN_LEFT (and MBTN_LEFT_DBL) once the mouse moves past
-- input-dragging-deadzone (default 3 px) to start window dragging — even in
-- fullscreen (where dragging does nothing) and even when left click is bound
-- to an action like Pause. Turn built-in dragging off in fullscreen and
-- whenever the active left-click setting is an action or the mouse is on the
-- close button; keep it when windowed with My config / Nothing (with a scaled
-- deadzone), without overwriting values the user set in mpv.conf.
local drag_user = mp.get_property_native("input-builtin-dragging")
local drag_overridden = false
local deadzone_user = mp.get_property_native("input-dragging-deadzone")

sync_dragging = function()
    if drag_user ~= nil then
        local fs = mp.get_property_bool("fullscreen")
        local action = fs and click_fs or click_win
        local no_drag = fs or bound or (action ~= "own" and action ~= "off")
        if no_drag then
            if not drag_overridden then
                drag_user = mp.get_property_bool("input-builtin-dragging")
                if drag_user then
                    mp.set_property_bool("input-builtin-dragging", false)
                    drag_overridden = true
                end
            end
        elseif drag_overridden then
            mp.set_property_bool("input-builtin-dragging", drag_user)
            drag_overridden = false
        end
    end
    if deadzone_user == 3 then
        mp.set_property_number("input-dragging-deadzone", math.max(12, math.floor(12 * screen.scale + 0.5)))
    end
end

sync_dragging()

mp.observe_property("osd-dimensions", "native", function(_, d)
    if type(d) == "table" and d.h and d.h > 0 then
        screen.w, screen.scale = 720 * d.w / d.h, d.h / 720
        if screen.raw_x then
            screen.x, screen.y = screen.raw_x / screen.scale, screen.raw_y / screen.scale
        end
        sync_dragging()
        update()
    end
end)
mp.observe_property("mouse-pos", "native", function(_, m)
    if type(m) == "table" and m.x then
        screen.raw_x, screen.raw_y = m.x, m.y
        screen.x, screen.y, screen.hover = m.x / screen.scale, m.y / screen.scale, m.hover ~= false
        update()
    end
end)
mp.observe_property("fullscreen", "bool", function()
    bind_click()
    sync_dragging()
    update()
end)
