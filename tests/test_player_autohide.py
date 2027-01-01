"""Auto-hide and coordinate-scaling tests for mpv player scripts.

Runs the real Lua scripts (player-soft.lua, player-deck.lua, player-mouse.lua,
skip-credits.lua) under LuaJIT/Lua with a deterministic mock `mp` API so we
can drive exact Wayland/startup property orderings (`mouse-pos` arriving before
`osd-dimensions`, stationary cursor resting in the bottom control zone on a new
mpv instance, fullscreen scale transitions, prepared `AHEAD_LUA` unpause, and
active hover after real movement).
"""

import json
import shutil
import subprocess
import unittest
from pathlib import Path

from tests import support  # noqa: F401

ROOT = Path(__file__).resolve().parent.parent
MPV_DIR = ROOT / "mpv"
LUA = shutil.which("luajit") or shutil.which("lua")

HARNESS = r"""
local script_path = arg[1]
local scenario = arg[2]

local now = 0
local timers = {}
local next_tid = 1
local props = {
    pause = false,
    fullscreen = true,
    volume = 100,
    ["volume-max"] = 130,
    mute = false,
    duration = 1440,
    ["time-pos"] = 10,
    ["sub-pos"] = 100,
    ["window-dragging"] = true,
    ["input-builtin-dragging"] = true,
    ["input-dragging-deadzone"] = 3,
    ["osd-dimensions"] = { w = 0, h = 0 },
    ["mouse-pos"] = { x = 0, y = 0, hover = false },
    ["track-list"] = {},
    ["chapter-list"] = {},
    ["media-title"] = "Episode 1",
    speed = 1,
    ["osd-level"] = 1,
    ["sub-delay"] = 0,
    ["audio-delay"] = 0,
    ["video-aspect-override"] = -1,
    panscan = 0,
    ["demuxer-cache-state"] = {},
}
local observers = {}
local events = {}
local messages = {}
local overlays = {}
local bindings = {}
local sent_messages = {}
local bound_keys = {}
local json_values = {} -- raw text → what parse_json gives back
local seeks = {}
local commands = {}
local quits = 0

local function clone_shallow(v)
    if type(v) ~= "table" then return v end
    local out = {}
    for k, val in pairs(v) do out[k] = val end
    return out
end

local function make_timer(delay, fn, periodic)
    local d = math.max(1e-6, delay or 0)
    local t = {
        id = next_tid,
        at = now + d,
        delay = d,
        fn = fn,
        periodic = periodic,
        alive = true,
    }
    next_tid = next_tid + 1
    function t:kill() self.alive = false end
    timers[#timers + 1] = t
    return t
end

local function advance(dt)
    local target = now + dt
    while true do
        local best, best_i = nil, nil
        for i = 1, #timers do
            local t = timers[i]
            if t.alive and t.at <= target + 1e-9 then
                if not best or t.at < best.at or (t.at == best.at and t.id < best.id) then
                    best, best_i = t, i
                end
            end
        end
        if not best then break end
        now = best.at
        if best.periodic then
            best.at = now + best.delay
        else
            best.alive = false
        end
        best.fn()
    end
    now = target
end

local function set_prop(name, val)
    props[name] = val
    for _, obs in ipairs(observers[name] or {}) do
        obs(name, clone_shallow(val))
    end
end

local function emit_event(name)
    for _, fn in ipairs(events[name] or {}) do fn() end
end

local function emit_msg(name, ...)
    for _, fn in ipairs(messages[name] or {}) do fn(...) end
end

local function any_overlay_visible()
    for _, ov in ipairs(overlays) do
        if ov.visible then return true end
    end
    return false
end

local function shown_text()
    local out = {}
    for _, ov in ipairs(overlays) do
        if ov.visible then out[#out + 1] = ov.data end
    end
    return table.concat(out, "\n")
end

-- What skip-credits.lua last told a player look: "label|click|idle".
local function last_state()
    for i = #sent_messages, 1, -1 do
        local m = sent_messages[i]
        if m[2] == "anime-hub-skip-state" then return m[3] .. "|" .. m[4] .. "|" .. m[5] end
    end
    return "none"
end

local function any_binding(prefix)
    for name, _ in pairs(bindings) do
        if name:sub(1, #prefix) == prefix then return true end
    end
    return false
end

local hooks = {}
_G.mp = {
    get_time = function() return now end,
    add_hook = function(name, _, fn) hooks[name] = fn end,
    add_timeout = function(delay, fn) return make_timer(delay, fn, false) end,
    add_periodic_timer = function(delay, fn) return make_timer(delay, fn, true) end,
    observe_property = function(name, kind, fn)
        observers[name] = observers[name] or {}
        observers[name][#observers[name] + 1] = fn
    end,
    register_event = function(name, fn)
        events[name] = events[name] or {}
        events[name][#events[name] + 1] = fn
    end,
    register_script_message = function(name, fn)
        messages[name] = messages[name] or {}
        messages[name][#messages[name] + 1] = fn
    end,
    get_property = function(name, def)
        local v = props[name]
        if v == nil then return def end
        return tostring(v)
    end,
    get_property_bool = function(name, def)
        local v = props[name]
        if v == nil then return def or false end
        return v == true
    end,
    get_property_number = function(name, def)
        local v = props[name]
        if type(v) == "number" then return v end
        return def
    end,
    get_property_native = function(name, def)
        local v = props[name]
        if v == nil then return def end
        return clone_shallow(v)
    end,
    set_property = function(name, val) props[name] = val end,
    set_property_bool = function(name, val) props[name] = val and true or false end,
    set_property_number = function(name, val) props[name] = val end,
    set_property_native = function(name, val) props[name] = val end,
    add_key_binding = function(key, name, fn) bindings[name] = fn; bound_keys[name] = key end,
    add_forced_key_binding = function(key, name, fn) bindings[name] = fn; bound_keys[name] = key end,
    remove_key_binding = function(name) bindings[name] = nil end,
    commandv = function(...)
        local a = { ... }
        commands[#commands + 1] = table.concat(a, " ")
        local i = a[1] == "osd-auto" and 2 or 1
        if a[i] == "script-message" then
            sent_messages[#sent_messages + 1] = a
        elseif a[i] == "seek" then
            seeks[#seeks + 1] = a[i + 1]
        elseif a[i] == "quit" then
            quits = quits + 1
        end
    end,
    command = function() end,
    create_osd_overlay = function()
        local ov = { visible = false, data = "", z = 0, hidden = false, history = {} }
        function ov:update()
            if not self.hidden then self.visible = (self.data or "") ~= "" end
            if self.record then self.history[#self.history + 1] = self.data or "" end
            if self.compute_bounds then
                local text = (self.data or ""):match("}(.*)$") or ""
                if text == "Wider label test" then return { x0 = 0, y0 = 0, x1 = 140, y1 = 20 } end
                if text == "Thin iiiiiiiiii" then return { x0 = 0, y0 = 0, x1 = 52, y1 = 20 } end
                return { x0 = 0, y0 = 0, x1 = 80, y1 = 20 }
            end
            return { x0 = 0, y0 = 0, x1 = 80, y1 = 20 }
        end
        function ov:remove()
            self.visible = false
        end
        overlays[#overlays + 1] = ov
        return ov
    end,
}

package.preload["mp.utils"] = function()
    return {
        parse_json = function(raw)
            if json_values[raw] then return json_values[raw] end
            if type(raw) == "string" and raw:find('"kind":"op"', 1, true) then
                return { segments = { { kind = "op", start = 5, ["end"] = 95 } } }
            elseif type(raw) == "string" and raw:find('"click_windowed":"own"', 1, true) then
                return { prefs = { click = "pause", click_windowed = "own", priority = "settings" } }
            elseif type(raw) == "string" and raw:find('"click_windowed":"menu"', 1, true) then
                return { prefs = { click = "pause", click_windowed = "menu", priority = "settings" } }
            elseif type(raw) == "string" and raw:find('"click":"pause"', 1, true) then
                return { prefs = { click = "pause", priority = "settings" } }
            end
            return nil
        end,
        file_info = function() return scenario == "menu_glass" and {} or nil end,
    }
end

dofile(script_path)

-- Initial property dispatch like real mpv startup.
set_prop("osd-dimensions", { w = 0, h = 0 })
set_prop("mouse-pos", { x = 0, y = 0, hover = false })
set_prop("pause", false)

local function emit_result(tbl)
    local parts = {}
    for k, v in pairs(tbl) do
        local s
        if type(v) == "boolean" then s = v and "true" or "false"
        elseif type(v) == "number" then s = tostring(v)
        else s = string.format("%q", tostring(v)) end
        parts[#parts + 1] = string.format("%q:%s", k, s)
    end
    print("{" .. table.concat(parts, ",") .. "}")
end

if scenario == "mouse_before_1440p_scale" then
    -- New mpv on 2560x1440: mouse-pos arrives in the middle of the screen
    -- (y=800 px = 400 in 720-space, well above controls) while scale is still 1.
    emit_event("start-file")
    emit_event("file-loaded")
    set_prop("mouse-pos", { x = 1280, y = 800, hover = true })
    set_prop("osd-dimensions", { w = 2560, h = 1440 })
    advance(0.5)
    local visible_soon = any_overlay_visible()
    advance(4.0)
    emit_result({
        visible_soon = visible_soon,
        visible_after = any_overlay_visible(),
        sub_pos = props["sub-pos"],
        bound = any_binding("hub-ui-") or any_binding("deck-"),
        window_dragging = props["window-dragging"],
    })
elseif scenario == "mouse_moved_before_1440p_scale" then
    -- Mouse even jiggles slightly before osd-dimensions reaches 2560x1440,
    -- still physically in the middle of the screen (y=800 -> 400 in 720-space).
    emit_event("start-file")
    emit_event("file-loaded")
    set_prop("mouse-pos", { x = 1280, y = 800, hover = true })
    set_prop("mouse-pos", { x = 1282, y = 800, hover = true })
    set_prop("osd-dimensions", { w = 2560, h = 1440 })
    advance(0.5)
    local visible_soon = any_overlay_visible()
    advance(4.0)
    emit_result({
        visible_soon = visible_soon,
        visible_after = any_overlay_visible(),
        sub_pos = props["sub-pos"],
        bound = any_binding("hub-ui-") or any_binding("deck-"),
        window_dragging = props["window-dragging"],
    })
elseif scenario == "resting_cursor_in_bottom_zone_on_startup" then
    -- New mpv opens while cursor is still resting at bottom-right (e.g. from
    -- clicking Skip / Finish / an episode tile) and user does not touch mouse.
    emit_event("start-file")
    emit_event("file-loaded")
    set_prop("osd-dimensions", { w = 2560, h = 1440 })
    set_prop("mouse-pos", { x = 2300, y = 1380, hover = true })
    advance(0.5)
    local visible_soon = any_overlay_visible()
    advance(4.0)
    local visible_after_rest = any_overlay_visible()
    local bound_after_rest = any_binding("hub-ui-") or any_binding("deck-")
    local dragging_after_rest = props["window-dragging"]
    -- Now user actively moves mouse inside the bottom bar: must appear and stay.
    set_prop("mouse-pos", { x = 2304, y = 1380, hover = true })
    advance(4.0)
    local visible_while_active_hover = any_overlay_visible()
    -- Moving mouse out of bottom zone hides it again.
    set_prop("mouse-pos", { x = 1280, y = 400, hover = true })
    advance(4.0)
    emit_result({
        visible_soon = visible_soon,
        visible_after_rest = visible_after_rest,
        bound_after_rest = bound_after_rest,
        dragging_after_rest = dragging_after_rest,
        visible_while_active_hover = visible_while_active_hover,
        visible_after_leave_zone = any_overlay_visible(),
    })
elseif scenario == "ahead_unpause_autohide" then
    -- Prepared online episode (AHEAD_LUA): starts paused with vo=null (0x0),
    -- file loads, then transitions to real 1440p window and unpauses.
    set_prop("pause", true)
    emit_event("start-file")
    emit_event("file-loaded")
    advance(3.0)
    local visible_while_paused = any_overlay_visible()
    set_prop("mouse-pos", { x = 1280, y = 900, hover = true })
    set_prop("osd-dimensions", { w = 2560, h = 1440 })
    set_prop("pause", false)
    advance(4.0)
    emit_result({
        visible_while_paused = visible_while_paused,
        visible_after_unpause = any_overlay_visible(),
        sub_pos = props["sub-pos"],
    })
elseif scenario == "close_button_before_1440p_scale" then
    -- player-mouse.lua: cursor in top-middle of 1440p screen (x=1300, y=60)
    -- arrives before osd-dimensions updates scale from 1 to 2.
    set_prop("fullscreen", true)
    set_prop("mouse-pos", { x = 1300, y = 60, hover = true })
    set_prop("osd-dimensions", { w = 2560, h = 1440 })
    advance(1.0)
    emit_result({
        visible_after = any_overlay_visible(),
        close_bound = bindings["hub-close"] ~= nil,
    })
elseif scenario == "close_button_in_a_window" then
    set_prop("fullscreen", false)
    set_prop("osd-dimensions", { w = 1280, h = 720 })
    set_prop("mouse-pos", { x = 640, y = 360, hover = true })
    advance(1.0)
    local middle = { visible = any_overlay_visible(), bound = bindings["hub-close"] ~= nil }
    set_prop("mouse-pos", { x = 1270, y = 10, hover = true })
    advance(1.0)
    local corner = { visible = any_overlay_visible(), bound = bindings["hub-close"] ~= nil,
        dragging = props["input-builtin-dragging"] }
    set_prop("mouse-pos", { x = 1270, y = 10, hover = false })
    advance(1.0)
    local left = { visible = any_overlay_visible(), bound = bindings["hub-close"] ~= nil,
        dragging = props["input-builtin-dragging"] }
    -- A small window: 50 px from the corner is still on the X.
    set_prop("osd-dimensions", { w = 640, h = 360 })
    set_prop("mouse-pos", { x = 590, y = 50, hover = true })
    advance(1.0)
    local small = bindings["hub-close"] ~= nil
    bindings["hub-close"]()
    emit_result({
        middle_visible = middle.visible, middle_bound = middle.bound,
        corner_visible = corner.visible, corner_bound = corner.bound, corner_dragging = corner.dragging,
        left_visible = left.visible, left_bound = left.bound, left_dragging = left.dragging,
        small_bound = small, quits = quits,
    })
elseif scenario == "leave_and_reenter_bottom_bar" then
    -- Mouse starts inside window, moves away to another monitor, then returns
    -- directly onto the bottom bar: controls must reappear and stay open.
    emit_event("start-file")
    emit_event("file-loaded")
    set_prop("osd-dimensions", { w = 2560, h = 1440 })
    set_prop("mouse-pos", { x = 1280, y = 400, hover = true })
    advance(4.0)
    set_prop("mouse-pos", { x = 1280, y = 400, hover = false })
    advance(0.5)
    set_prop("mouse-pos", { x = 1280, y = 1380, hover = true })
    advance(4.0)
    emit_result({
        visible_after_reenter = any_overlay_visible(),
    })
elseif scenario == "skip_pill_before_1440p_scale" then
    -- Standalone skip-credits.lua: pill shown while scale=1, mouse at (1200, 620)
    -- looks hovered at scale=1 (in bottom-right corner), then osd-dimensions
    -- jumps to 2560x1440 (mouse is really at 600, 310 — middle of screen).
    -- Pill must un-hover and expire after 8 s instead of staying stuck forever.
    emit_event("start-file")
    emit_msg("anime-hub-segments", '{"segments":[{"kind":"op","start":5,"end":95}]}')
    set_prop("mouse-pos", { x = 1200, y = 605, hover = true })
    set_prop("time-pos", 10)
    local visible_soon = any_overlay_visible()
    set_prop("osd-dimensions", { w = 2560, h = 1440 })
    advance(10.0)
    emit_result({
        visible_soon = visible_soon,
        visible_after = any_overlay_visible(),
    })
elseif scenario == "dragging_toggles_with_fullscreen" then
    -- Starts fullscreen: built-in dragging must be off so moving the mouse
    -- while clicking never cancels MBTN_LEFT / MBTN_LEFT_DBL.
    set_prop("osd-dimensions", { w = 2560, h = 1440 })
    local fs_drag = props["input-builtin-dragging"]
    local fs_deadzone = props["input-dragging-deadzone"]
    -- Leave fullscreen: built-in dragging returns, with scaled deadzone (24 px at 1440p).
    set_prop("fullscreen", false)
    local win_drag = props["input-builtin-dragging"]
    local win_deadzone = props["input-dragging-deadzone"]
    -- Re-enter fullscreen: built-in dragging turns back off.
    set_prop("fullscreen", true)
    local fs_drag_again = props["input-builtin-dragging"]
    -- Windowed at 1080p rescales deadzone to 18 px.
    set_prop("fullscreen", false)
    set_prop("osd-dimensions", { w = 1920, h = 1080 })
    local win_1080_deadzone = props["input-dragging-deadzone"]
    emit_result({
        fs_drag = fs_drag,
        fs_deadzone = fs_deadzone,
        win_drag = win_drag,
        win_deadzone = win_deadzone,
        fs_drag_again = fs_drag_again,
        win_1080_deadzone = win_1080_deadzone,
    })
elseif scenario == "dragging_respects_user_mpv_conf" then
    -- User already disabled built-in dragging and set a custom deadzone before
    -- script load; toggling fullscreen must not overwrite either.
    -- Reset and re-run with custom initial properties.
    props["input-builtin-dragging"] = false
    props["input-dragging-deadzone"] = 40
    props["fullscreen"] = true
    observers = {}
    dofile(script_path)
    set_prop("osd-dimensions", { w = 2560, h = 1440 })
    local fs_drag = props["input-builtin-dragging"]
    set_prop("fullscreen", false)
    local win_drag = props["input-builtin-dragging"]
    local win_deadzone = props["input-dragging-deadzone"]
    emit_result({
        fs_drag = fs_drag,
        win_drag = win_drag,
        win_deadzone = win_deadzone,
    })
elseif scenario == "dragging_safe_on_older_mpv" then
    -- mpv < 0.39 lacks input-builtin-dragging / input-dragging-deadzone.
    props["input-builtin-dragging"] = nil
    props["input-dragging-deadzone"] = nil
    props["fullscreen"] = true
    observers = {}
    dofile(script_path)
    set_prop("osd-dimensions", { w = 2560, h = 1440 })
    set_prop("fullscreen", false)
    emit_result({
        drag_is_nil = props["input-builtin-dragging"] == nil,
        deadzone_is_nil = props["input-dragging-deadzone"] == nil,
    })
elseif scenario == "click_splits_fullscreen_and_windowed" then
    -- Separate actions: Pause in fullscreen, My config (unbound) when windowed.
    set_prop("fullscreen", true)
    emit_msg("anime-hub-info", '{"prefs":{"click":"pause","click_windowed":"own"}}')
    local fs_bound = bindings["hub-click-fs"] ~= nil and bindings["hub-click-win"] == nil
    local fs_drag = props["input-builtin-dragging"]
    set_prop("fullscreen", false)
    local win_unbound = bindings["hub-click-fs"] == nil and bindings["hub-click-win"] == nil and bindings["hub-click"] == nil
    local win_own_drag = props["input-builtin-dragging"]
    -- Separate actions: Pause in fullscreen, Menu when windowed -> dragging off in windowed too.
    emit_msg("anime-hub-info", '{"prefs":{"click":"pause","click_windowed":"menu"}}')
    local win_menu_bound = bindings["hub-click-win"] ~= nil and bindings["hub-click-fs"] == nil
    local win_menu_drag = props["input-builtin-dragging"]
    bindings["hub-click-win"]()
    local menu_sent = #sent_messages == 1 and sent_messages[1][2] == "anime-hub-menu"
    -- Omitting click_windowed falls back to click (backwards compatible) and disables dragging too.
    emit_msg("anime-hub-info", '{"prefs":{"click":"pause"}}')
    local fallback_shared = bindings["hub-click"] ~= nil and bindings["hub-click-win"] == nil
    local fallback_drag = props["input-builtin-dragging"]
    emit_result({
        fs_bound = fs_bound,
        fs_drag = fs_drag,
        win_unbound = win_unbound,
        win_own_drag = win_own_drag,
        win_menu_bound = win_menu_bound,
        win_menu_drag = win_menu_drag,
        menu_sent = menu_sent,
        fallback_shared = fallback_shared,
        fallback_drag = fallback_drag,
    })
elseif scenario == "skip_keys_follow_skip_length" then
    -- player-mouse.lua: Back and Forward jump by Settings → Player → Skip
    -- length on their keys, moved or not (a plain ← in mpv goes 5 s).
    local function info(bind)
        local raw = "info" .. tostring(next(bind) or "")
        json_values[raw] = { prefs = { skip = 30, keys = { bind = bind, free = {},
            all = { pause = "SPACE", back = "LEFT", forward = "RIGHT" } } } }
        emit_msg("anime-hub-info", raw)
    end
    info({})
    local back, forward = bound_keys["hub-key-back"], bound_keys["hub-key-forward"]
    local pause = bindings["hub-key-pause"] ~= nil
    bindings["hub-key-back"]()
    bindings["hub-key-forward"]()
    info({ back = "a" })
    bindings["hub-key-back"]()
    emit_result({ back = back, forward = forward, pause = pause, moved_back = bound_keys["hub-key-back"],
        seeks = table.concat(seeks, " ") })
elseif scenario == "moved_keys_use_osd_auto" then
    -- Moved hotkeys (e.g. speed, volume, second keys) and wheel actions must
    -- pass osd-auto so mpv shows its OSD text (Speed: 1.1, Volume: 105%, etc.),
    -- while script-message actions stay direct.
    json_values["osd_keys"] = {
        prefs = {
            wheel = "volume",
            keys = {
                bind = { speed_up = "PGUP", speed_down = "PGDWN", menu = "F1" },
                bind2 = { speed_reset = "r" },
                free = { "]", "[" },
                all = { back = "LEFT", forward = "RIGHT" },
            },
        },
    }
    emit_msg("anime-hub-info", "osd_keys")
    bindings["hub-key-speed_up"]()
    bindings["hub-key-speed_down"]()
    bindings["hub-key2-speed_reset"]()
    bindings["hub-key-menu"]()
    bindings["hub-wheel-up"]()
    emit_result({ commands = table.concat(commands, "|") })
elseif scenario == "moved_keys_notify_custom_hud" then
    props["user-data/anime-hub/hud"] = true
    json_values["hud_keys"] = {
        prefs = {
            skip = 10,
            wheel = "volume",
            keys = {
                bind = { speed_up = "PGUP", screenshot = "F2", pct_30 = "3", chapter_next = "n" },
                free = { "]" },
                all = { back = "LEFT", forward = "RIGHT" },
            },
        },
    }
    emit_msg("anime-hub-info", "hud_keys")
    bindings["hub-key-speed_up"]()
    bindings["hub-key-forward"]()
    bindings["hub-key-pct_30"]()
    bindings["hub-key-screenshot"]()
    bindings["hub-wheel-up"]()
    local hud_msgs = {}
    for _, m in ipairs(sent_messages) do
        if m[2] == "anime-hub-hud" then
            hud_msgs[#hud_msgs + 1] = table.concat(m, " ", 3)
        end
    end
    emit_result({ hud_msgs = table.concat(hud_msgs, "|") })
elseif scenario == "custom_hud_lifecycle" then
    local function find_hud()
        for _, ov in ipairs(overlays) do
            if ov.z == 25 then return ov end
        end
    end
    set_prop("osd-dimensions", { w = 2560, h = 1440 })
    emit_event("start-file")
    emit_event("file-loaded")
    local hud_ov = find_hud()
    -- Startup grace: changing speed right on startup must not flash HUD.
    set_prop("speed", 1.25)
    local startup_visible = hud_ov.visible
    advance(1.0)
    -- Speed change after startup shows formatted value and auto-hides.
    set_prop("speed", 1.5)
    advance(0.1)
    local speed_visible = hud_ov.visible
    local speed_text = hud_ov.data
    advance(2.0)
    local speed_hidden_after = not hud_ov.visible
    -- Rapid seeks stack (+10 s -> +20 s) and show landed clock.
    props["time-pos"] = 512
    emit_msg("anime-hub-hud", "seek", "10")
    advance(0.15)
    emit_msg("anime-hub-hud", "seek", "10")
    advance(0.05)
    local seek_data = hud_ov.data
    -- Backward seek moves to left third in Float.
    advance(1.5)
    emit_msg("anime-hub-hud", "seek", "-10")
    advance(0.05)
    local back_data = hud_ov.data
    advance(1.5)
    -- Volume & mute
    set_prop("volume", 115)
    advance(0.05)
    local vol_data = hud_ov.data
    set_prop("mute", true)
    advance(0.05)
    local mute_data = hud_ov.data
    advance(2.0)
    -- Natural chapter change (no hotkey/seek) stays silent.
    set_prop("chapter", 1)
    advance(0.05)
    local natural_chapter_visible = hud_ov.visible
    -- Subtitles message shows cleanly.
    emit_msg("anime-hub-hud", "msg", "subs", "Easy-read", "On")
    advance(0.05)
    local msg_data = hud_ov.data
    advance(2.0)
    emit_result({
        osd_level = props["osd-level"],
        hud_flag = props["user-data/anime-hub/hud"] == true,
        startup_visible = startup_visible,
        speed_visible = speed_visible,
        speed_has_val = speed_text:find("1.5×", 1, true) ~= nil,
        speed_hidden_after = speed_hidden_after,
        seek_stacked = seek_data:find("+20 s", 1, true) ~= nil,
        seek_has_clock = seek_data:find("08:42", 1, true) ~= nil,
        seek_fwd_x = tonumber(seek_data:match("pos%(([%d%.]+),358%.00%)")) or 0,
        seek_back_x = tonumber(back_data:match("pos%(([%d%.]+),358%.00%)")) or 0,
        vol_has_pct = vol_data:find("115%", 1, true) ~= nil,
        mute_has_lbl = mute_data:find("Muted", 1, true) ~= nil,
        natural_chapter_visible = natural_chapter_visible,
        msg_has_easyread = msg_data:find("Easy-read", 1, true) ~= nil and msg_data:find("On", 1, true) ~= nil,
        hidden_at_end = not hud_ov.visible,
    })
elseif scenario == "playhead_beside_skip_pill" then
    -- player-soft.lua: the skip pill cuts the seek bar where its taper starts.
    -- The playhead's glow must not be cut with it (a hard vertical seam), and
    -- once the playhead runs under the pill, no knob is left half-drawn.
    emit_event("start-file")
    emit_event("file-loaded")
    set_prop("osd-dimensions", { w = 1280, h = 720 })
    json_values["seg"] = { segments = { { kind = "ed", start = 1100, ["end"] = 1440, finish = true } } }
    emit_msg("anime-hub-segments", "seg")
    emit_msg("anime-hub-skip-state", "Finish episode", "1", "0")
    local function glow_at(pos)
        set_prop("time-pos", pos)
        set_prop("mouse-pos", { x = 600, y = 625, hover = true })
        advance(0.6)
        set_prop("mouse-pos", { x = 601, y = 625, hover = true })
        advance(0.6)
        for _, ov in ipairs(overlays) do
            for line in (ov.data or ""):gmatch("[^\n]+") do
                if ov.visible and line:find("\\blur%d\\p1") then return line end
            end
        end
        return nil
    end
    local before = glow_at(1300)
    local under = glow_at(1420)
    emit_result({
        glow = before ~= nil,
        glow_cut = before ~= nil and before:find("\\clip", 1, true) ~= nil,
        glow_under_pill = under ~= nil,
    })
elseif scenario == "bar_meets_skip_pill" then
    -- player-soft.lua: wherever an ending stops, no piece of the seek bar
    -- may end in a round cap just short of the skip pill's taper (a dark notch).
    emit_event("start-file")
    emit_event("file-loaded")
    set_prop("osd-dimensions", { w = 1280, h = 720 })
    set_prop("time-pos", 1200)
    emit_msg("anime-hub-skip-state", "Skip ending", "1", "0")
    local notches, checked = {}, 0
    for stop = 1330, 1390 do
        local raw = "seg" .. stop
        json_values[raw] = { marks = true, segments = { { kind = "ed", start = 1100, ["end"] = stop } } }
        emit_msg("anime-hub-segments", raw)
        set_prop("mouse-pos", { x = 600, y = 640 + stop % 2, hover = true })
        advance(1.0)
        local X, front = nil, nil
        for _, ov in ipairs(overlays) do
            if ov.visible and ov.z == 5 then X = tonumber((ov.data or ""):match("\\clip%(m ([%d.]+)")) end
            if ov.visible and ov.z == 0 and not ov.hidden then front = ov.data end
        end
        if X and front then
            checked = checked + 1
            for line in front:gmatch("[^\n]+") do
                local path = line:match("\\p1}(m [^{]*)")
                if path and line:find("\\clip(0,0,", 1, true) and not line:find("\\blur", 1, true) then
                    local right, n = -1, 0
                    for v in path:gmatch("-?[%d.]+") do
                        n = n + 1
                        if n % 2 == 1 then right = math.max(right, tonumber(v)) end
                    end
                    if right > X - 6 and right < X - 0.5 then notches[#notches + 1] = stop end
                end
            end
        end
    end
    emit_result({ checked = checked, notches = table.concat(notches, " ") })
elseif scenario == "hud_easyread_from_settings" then
    -- Easy-read on from Settings (in anime-hub-info, never toggled live):
    -- sub-easyread hides/restores native subs after each track change, and
    -- the HUD must keep the track message instead of calling that a toggle.
    local function find_hud()
        for _, ov in ipairs(overlays) do
            if ov.z == 25 then return ov end
        end
    end
    props["track-list"] = { { id = 1, type = "sub", lang = "eng", title = "English", selected = true } }
    props.sid = "1"
    set_prop("osd-dimensions", { w = 1920, h = 1080 })
    json_values["er_info"] = { title = "Show", easy_read = { on = true, anchors = "bigger" } }
    emit_event("start-file")
    emit_event("file-loaded")
    emit_msg("anime-hub-info", "er_info")
    set_prop("sid", "1")
    set_prop("sub-visibility", false)
    advance(1.0)
    local hud_ov = find_hud()
    props["track-list"][1].selected = false
    set_prop("sid", "no")
    advance(0.02)
    set_prop("sub-visibility", true)
    advance(0.05)
    local off_data = hud_ov.data
    advance(3.0)
    props["track-list"][1].selected = true
    set_prop("sid", "1")
    advance(0.02)
    set_prop("sub-visibility", false)
    advance(0.05)
    local on_data = hud_ov.data
    emit_result({
        off_says_off = off_data:find("Off", 1, true) ~= nil,
        off_says_on = off_data:find("· On", 1, true) ~= nil,
        on_says_track = on_data:find("English", 1, true) ~= nil,
        on_says_off = on_data:find("Off", 1, true) ~= nil,
    })
elseif scenario == "hud_easyread_picture_subs" then
    -- Easy-read leaves picture subtitles (PGS/VobSub) alone and sends no HUD
    -- of its own: `v` on one must still say On/Off.
    local function find_hud()
        for _, ov in ipairs(overlays) do
            if ov.z == 25 then return ov end
        end
    end
    props["track-list"] = { { id = 1, type = "sub", lang = "eng", title = "English", codec = "hdmv_pgs_subtitle", selected = true } }
    props["current-tracks/sub/codec"] = "hdmv_pgs_subtitle"
    props.sid = "1"
    set_prop("osd-dimensions", { w = 1920, h = 1080 })
    json_values["er_info"] = { title = "Show", easy_read = { on = true, anchors = "bigger" } }
    emit_event("start-file")
    emit_event("file-loaded")
    emit_msg("anime-hub-info", "er_info")
    set_prop("sid", "1")
    set_prop("sub-visibility", true)
    advance(1.0)
    set_prop("sub-visibility", false)
    advance(0.05)
    local hud_ov = find_hud()
    emit_result({ says_off = hud_ov ~= nil and hud_ov.data:find("Off", 1, true) ~= nil })
elseif scenario == "names_escaped" then
    -- A title/episode with a literal \N must stay one line: libass has no
    -- \\ escape, so the backslash needs a zero-width no-break space after it.
    set_prop("osd-dimensions", { w = 1920, h = 1080 })
    json_values["esc_info"] = { title = "Show\\Name", episode = "Part\\N2" }
    emit_event("start-file")
    emit_event("file-loaded")
    emit_msg("anime-hub-info", "esc_info")
    set_prop("pause", true)
    set_prop("mouse-pos", { x = 960, y = 1000, hover = true })
    set_prop("mouse-pos", { x = 964, y = 1000, hover = true })
    advance(1.0)
    local all = {}
    for _, ov in ipairs(overlays) do all[#all + 1] = ov.data or "" end
    local data = table.concat(all, "\n")
    emit_result({
        shown = data:find("Part", 1, true) ~= nil,
        zw_escaped = data:find("\\\239\187\191N2", 1, true) ~= nil,
        doubled = data:find("\\\\", 1, true) ~= nil,
        shadow_tag = data:find("\\shadow", 1, true) ~= nil,
    })
elseif scenario == "deck_dock_layout" then
    -- L1-4: the Deck dock in a given window. Sweeps clicks along the narrow
    -- layout's seek row and along the one-row dock, counting absolute seeks.
    local win_w, win_h = tonumber(arg[3]), tonumber(arg[4])
    local scale = win_h / 720
    local osd_w = math.floor(720 * win_w / win_h)
    set_prop("osd-dimensions", { w = win_w, h = win_h })
    emit_event("start-file")
    emit_event("file-loaded")
    set_prop("demuxer-cache-state", { ["cache-duration"] = 40, ["seekable-ranges"] = {} })
    set_prop("pause", true)
    local function move(x, y)
        set_prop("mouse-pos", { x = x * scale, y = y * scale, hover = true })
    end
    move(osd_w / 2, 700)
    move(osd_w / 2 + 2, 700)
    advance(1.0)
    local function abs_seeks()
        local n = 0
        for _, c in ipairs(commands) do
            if c:find("absolute", 1, true) then n = n + 1 end
        end
        return n
    end
    local function click(x, y)
        move(x, y)
        advance(0.02)
        local before, cmds = abs_seeks(), #commands
        local fn = bindings["deck-click"]
        if fn then
            fn({ event = "down" })
            fn({ event = "up" })
        end
        advance(0.08)
        return abs_seeks() > before, cmds
    end
    local function sweep(y)
        local lo, hi, n = nil, nil, 0
        for x = 0, osd_w, 2 do
            if click(x, y) then
                n = n + 1
                lo = lo or x
                hi = x
            end
        end
        return n, lo or -1, hi or -1
    end
    local top_n, top_lo, top_hi = sweep(663)   -- the narrow seek row
    local row_n, row_lo, row_hi = sweep(698)   -- the one-row dock / narrow buttons row
    -- Play sits on the buttons row in both layouts.
    local _, at = click(108, 698)
    local play = false
    for i = at + 1, #commands do
        if commands[i] == "cycle pause" then play = true end
    end
    -- Hover the middle of the seek bar: the time bubble floats above it.
    local track_y = top_n > 0 and 663 or 698
    local mid_x = top_n > 0 and (top_lo + top_hi) / 2 or (row_lo + row_hi) / 2
    move(mid_x, track_y)
    move(mid_x + 1, track_y)
    advance(0.3)
    local screen_data = overlays[1].data or ""
    local bubble_y = nil
    for line in screen_data:gmatch("[^\n]+") do
        local y = line:match("\\pos%([%d%.]+,([%d%.]+)%).-\\fs15.-}%d%d:%d%d$")
        local text = line:match("}(%d%d:%d%d)$")
        if y and text and text ~= "00:10" and text ~= "24:00" then bubble_y = tonumber(y) end
    end
    -- The remaining-time clock right of the seek bar still toggles.
    local clock_y = top_n > 0 and 663 or 698
    local clock_x = (top_n > 0 and top_hi or row_hi) + 20
    move(clock_x, clock_y)
    advance(0.3)
    local function shows_left() return (overlays[1].data or ""):find("}%-%d%d:%d%d") ~= nil end
    local was_left = shows_left()
    local f = bindings["deck-click"]
    if f then f({ event = "down" }); f({ event = "up" }) end
    advance(0.3)
    local remaining = shows_left() ~= was_left
    -- The skip tab grows out of the dock's top edge.
    emit_msg("anime-hub-skip-state", "Skip Opening", "1", "0")
    advance(1.0)
    local tab_bottom = nil
    for _, ov in ipairs(overlays) do
        if ov.z == 20 then tab_bottom = tonumber((ov.data or ""):match("\\clip%(0,0,%d+,([%d%.]+)%)")) end
    end
    emit_result({
        top_n = top_n, top_lo = top_lo, top_hi = top_hi,
        row_n = row_n, row_lo = row_lo, row_hi = row_hi,
        play = play, bubble_y = bubble_y or -1, remaining = remaining,
        tab_bottom = tab_bottom or -1,
        loaded_label = screen_data:find("+00:40", 1, true) ~= nil,
    })
elseif scenario == "hud_mpv_only_actions" then
    -- L1-6: at osd-level 0 the HUD answers for z/x sub delay, l A-B loop and
    -- A aspect; the look's own menu changes and episode start stay quiet.
    local function find_hud()
        for _, ov in ipairs(overlays) do
            if ov.z == 25 then return ov end
        end
    end
    set_prop("osd-dimensions", { w = 1920, h = 1080 })
    emit_event("start-file")
    emit_event("file-loaded")
    local hud_ov = find_hud()
    -- Restored at startup: no flash.
    set_prop("sub-delay", 0.3)
    set_prop("video-aspect-override", 1.333333)
    local startup_visible = hud_ov.visible
    advance(1.0)
    local function shown_after(fn)
        advance(3.0)
        fn()
        advance(0.05)
        return hud_ov.visible and hud_ov.data or ""
    end
    local d1 = shown_after(function() set_prop("sub-delay", 0.4) end)
    local d2 = shown_after(function() set_prop("sub-delay", -0.1) end)
    local d0 = shown_after(function() set_prop("sub-delay", 0) end)
    local a1 = shown_after(function() set_prop("ab-loop-a", 83) end)
    local a2 = shown_after(function() set_prop("ab-loop-b", 105) end)
    local a3 = shown_after(function()
        set_prop("ab-loop-a", "no")
        set_prop("ab-loop-b", "no")
    end)
    local r1 = shown_after(function() set_prop("video-aspect-override", 2.35) end)
    local r0 = shown_after(function() set_prop("video-aspect-override", -1) end)
    -- The same changes through our own menus (keyboard in the right-click
    -- menu: Subtitles → Delay slider, Video → Shape picker) stay quiet.
    local function key(name)
        for bname, fn in pairs(bindings) do
            if bname:sub(-(#name + 5)) == "-key-" .. name then fn(); advance(0.05); return end
        end
        error("no menu key " .. name)
    end
    local function via_menu(row, slider_downs, prop, native)
        advance(3.0)
        emit_msg("anime-hub-menu")
        advance(0.1)
        for _ = 2, row do key("DOWN") end
        key("RIGHT")                                  -- into the submenu, on its first or picked row
        for _ = 1, slider_downs do key("DOWN") end
        local was = props[prop]
        bindings[next_key_name("RIGHT")]()
        local changed = props[prop] ~= was
        set_prop(prop, native or props[prop])        -- mpv's change notice
        advance(0.05)
        local data = hud_ov.visible and hud_ov.data or ""
        emit_msg("anime-hub-menu")                    -- close
        return changed, data
    end
    function next_key_name(name)
        for bname, _ in pairs(bindings) do
            if bname:sub(-(#name + 5)) == "-key-" .. name then return bname end
        end
    end
    -- Subtitles submenu rows: Off, then Delay.
    local delay_changed, delay_data = via_menu(2, 1, "sub-delay")
    -- Video submenu: the Shape picker first (Auto → 16:9).
    local aspect_changed, aspect_data = via_menu(5, 0, "video-aspect-override", 16 / 9)
    emit_result({
        delay_changed = delay_changed,
        delay_menu_quiet = delay_data:find("Sub delay", 1, true) == nil,
        aspect_changed = aspect_changed,
        aspect_menu_quiet = aspect_data:find("Aspect", 1, true) == nil,
        startup_visible = startup_visible,
        d1 = d1:find("Sub delay", 1, true) ~= nil and d1:find("+0.4 s", 1, true) ~= nil,
        d2 = d2:find("-0.1 s", 1, true) ~= nil,
        d0 = d0:find("0.0 s", 1, true) ~= nil and d0:find("+0.0", 1, true) == nil,
        a1 = a1:find("A-B loop", 1, true) ~= nil and a1:find("A set (01:23)", 1, true) ~= nil,
        a2 = a2:find("01:23 – 01:45", 1, true) ~= nil,
        a3 = a3:find("Off", 1, true) ~= nil,
        r1 = r1:find("Aspect", 1, true) ~= nil and r1:find("21:9", 1, true) ~= nil,
        r0 = r0:find("Auto", 1, true) ~= nil,
    })
elseif scenario == "top_subs_step_below_the_title" then
    -- Plain text: a wider margin moves top and bottom lines. Styled (ASS): only sub-pos.
    local function shot()
        return string.format("%g %g %g", props["sub-pos"], props["sub-margin-y"], props["user-data/anime-hub/sub-drop"] or 0)
    end
    set_prop("current-tracks/sub/codec", "subrip")
    props["sub-margin-y"] = 34
    emit_event("start-file")
    emit_event("file-loaded")
    set_prop("osd-dimensions", { w = 1920, h = 1080 })
    set_prop("mouse-pos", { x = 960, y = 1040, hover = true })
    set_prop("mouse-pos", { x = 964, y = 1040, hover = true })
    advance(0.5)
    local text = shot()
    set_prop("current-tracks/sub/codec", "ass")
    local styled = shot()
    set_prop("current-tracks/sub/codec", "webvtt")
    local again = shot()
    set_prop("mouse-pos", { x = 960, y = 300, hover = true })
    advance(5.0)
    emit_result({ text = text, styled = styled, again = again, home = shot() })
elseif scenario == "sub_pos_moved_while_lifted" then
    -- Controls up lift the subs; r/R pressed meanwhile must survive the hide.
    emit_event("start-file")
    emit_event("file-loaded")
    set_prop("osd-dimensions", { w = 1920, h = 1080 })
    set_prop("mouse-pos", { x = 960, y = 1040, hover = true })
    set_prop("mouse-pos", { x = 964, y = 1040, hover = true })
    advance(0.5)
    local lifted = props["sub-pos"]
    props["sub-pos"] = lifted - 2
    set_prop("mouse-pos", { x = 960, y = 300, hover = true })
    advance(5.0)
    local after_move = props["sub-pos"]
    -- Untouched lift still comes back home exactly.
    set_prop("mouse-pos", { x = 960, y = 1040, hover = true })
    set_prop("mouse-pos", { x = 964, y = 1040, hover = true })
    advance(0.5)
    local lifted_again = props["sub-pos"]
    set_prop("mouse-pos", { x = 960, y = 300, hover = true })
    advance(5.0)
    emit_result({
        visible_lifted = lifted < 100,
        after_move = after_move,
        lifted_again = lifted_again < after_move,
        after_plain = props["sub-pos"],
    })
elseif scenario == "soft_fade_uses_smooth_curve" then
    local function by_z(z)
        for _, ov in ipairs(overlays) do if ov.z == z and not ov.hidden then return ov end end
    end
    local back_ov, front_ov = by_z(-10), by_z(0)
    back_ov.record = true
    set_prop("osd-dimensions", { w = 1280, h = 720 })
    emit_event("start-file")
    emit_event("file-loaded")
    advance(0.4)
    local in_alphas, seen = 0, {}
    for _, frame in ipairs(back_ov.history) do
        local a = frame:match("1a&H(%x%x)&")
        if a and not seen[a] then seen[a] = true; in_alphas = in_alphas + 1 end
    end
    local full_alpha = back_ov.data:match("1a&H(%x%x)&") or ""
    -- Let it fade out after HIDE_AFTER (2 s), record fade-out frames.
    back_ov.history = {}
    advance(3.0)
    local out_alphas, seen_out = 0, {}
    for _, frame in ipairs(back_ov.history) do
        local a = frame:match("1a&H(%x%x)&")
        if a and not seen_out[a] then seen_out[a] = true; out_alphas = out_alphas + 1 end
    end
    local hidden_after = not back_ov.visible and not front_ov.visible
    -- Mid-fade reversal: fade in, start fading out, poke halfway through.
    set_prop("mouse-pos", { x = 640, y = 300, hover = true })
    advance(0.35)
    advance(1.75) -- 0.10 s into the 0.28 s fade-out (total 2.10 s > HIDE_AFTER 2 s)
    local mid_alpha = tonumber(back_ov.data:match("1a&H(%x%x)&") or "FF", 16)
    back_ov.history = {}
    set_prop("mouse-pos", { x = 645, y = 300, hover = true })
    advance(0.35)
    local max_alpha_on_reverse = 0
    for _, frame in ipairs(back_ov.history) do
        local a = tonumber(frame:match("1a&H(%x%x)&") or "0", 16)
        if a > max_alpha_on_reverse then max_alpha_on_reverse = a end
    end
    emit_result({
        in_alphas = in_alphas,
        out_alphas = out_alphas,
        full_alpha = full_alpha,
        hidden_after = hidden_after,
        mid_alpha = mid_alpha,
        max_alpha_on_reverse = max_alpha_on_reverse,
        visible_after_reverse = back_ov.visible and front_ov.visible,
    })
elseif scenario == "soft_taper_follows_bar_hover" then
    local function by_z(z)
        for _, ov in ipairs(overlays) do if ov.z == z and not ov.hidden then return ov end end
    end
    local tab_ov = by_z(5)
    set_prop("osd-dimensions", { w = 1280, h = 720 })
    set_prop("duration", 1440)
    set_prop("time-pos", 100)
    emit_event("start-file")
    emit_event("file-loaded")
    advance(0.4)
    emit_msg("anime-hub-skip-state", "Skip opening", "1", "0")
    advance(0.7)
    set_prop("mouse-pos", { x = 640, y = 300, hover = true })
    advance(0.05)
    local idle_alpha = tonumber(tab_ov.data:match("1a&H(%x%x)&") or "FF", 16)
    -- Hover on the right side of the seek bar near the taper.
    set_prop("mouse-pos", { x = 1120, y = 625, hover = true })
    advance(0.05)
    local hover_alpha = tonumber(tab_ov.data:match("1a&H(%x%x)&") or "FF", 16)
    emit_result({
        idle_alpha = idle_alpha,
        hover_alpha = hover_alpha,
    })
elseif scenario == "chapters_menu_hides_synthetic_episode" then
    local function by_z(z)
        for _, ov in ipairs(overlays) do if ov.z == z and not ov.hidden then return ov end end
    end
    local main_ov = by_z(12)
    set_prop("osd-dimensions", { w = 1280, h = 720 })
    set_prop("chapter-list", {
        { time = 0, title = "Prologue" },
        { time = 90, title = "Opening" },
        { time = 180, title = "Episode" },
        { time = 1300, title = "Ending" },
    })
    emit_event("start-file")
    emit_event("file-loaded")
    advance(0.5)
    emit_msg("anime-hub-menu")
    advance(0.05)
    local down = bindings["deck-key-DOWN"] or bindings["hub-ui-key-DOWN"]
    local enter = bindings["deck-key-ENTER"] or bindings["hub-ui-key-ENTER"]
    for _ = 1, 5 do down() end -- no episode list here, so Chapters comes after Picture
    enter()
    advance(0.6)
    local data = (main_ov.data or "") .. "\n"
    emit_result({
        has_prologue = data:find("}Prologue\n", 1, true) ~= nil,
        has_opening = data:find("}Opening\n", 1, true) ~= nil,
        has_ending = data:find("}Ending\n", 1, true) ~= nil,
        has_episode = data:find("}Episode\n", 1, true) ~= nil,
    })
elseif scenario:sub(1, 5) == "menu_" then
    -- player-menus.lua, through either look: its card is the overlay at z 12.
    local ov
    for _, o in ipairs(overlays) do if o.z == 12 then ov = o end end
    local W, deck = 1280, script_path:find("deck", 1, true) ~= nil
    set_prop("osd-dimensions", { w = W, h = 720 })
    emit_event("start-file")
    emit_event("file-loaded")
    local eps = {}
    for i = 1, 14 do eps[i] = { id = "e" .. i, number = i, title = i ~= 11 and "Name " .. i or nil, watched = i < 9, online = false } end
    json_values["menu_info"] = { title = "Show", episode = "Season 1 · Episode 9", current = "e9", episodes = eps, accent = "#8fc7b5" }
    emit_msg("anime-hub-info", "menu_info")
    set_prop("track-list", {
        { type = "audio", id = 1, selected = true, lang = "und" },
        { type = "sub", id = 1, selected = true, external = true, title = "0xhnc6h4e9vh6avn.vtt", ["external-filename"] = "https://x/0xhnc6h4e9vh6avn.vtt?a=1" },
        { type = "sub", id = 2, external = true, lang = "en", title = "E01.en.vtt", ["external-filename"] = "/tv/E01.en.vtt" },
        { type = "sub", id = 3, lang = "ger", title = "Signs" },
    })
    set_prop("sid", 1)
    local function move(x, y) set_prop("mouse-pos", { x = x, y = y, hover = true }) advance(0.03) end
    local function click(x, y)
        move(x - 2, y)
        move(x, y)
        local fn = bindings["hub-ui-click"] or bindings["deck-click"]
        if not fn then return false end
        fn({ event = "down" })
        advance(0.05)
        fn({ event = "up" })
        advance(0.6)
        return true
    end
    local X = deck and { list = W - 74, tune = W - 114, audio = W - 154, subs = W - 194 } or { list = 55, tune = W - 105, audio = W - 155, subs = W - 205 }
    local BY = deck and 698 or 670
    local function shows(s) return ov.visible and ov.data:find(s, 1, true) ~= nil end
    local function at(s) -- where a text stands
        for line in (ov.data .. "\n"):gmatch("(.-)\n") do
            if line:sub(-#s - 1) == "}" .. s then
                local x, y = line:match("\\pos%(([%d.]+),([%d.]+)%)")
                return tonumber(x), tonumber(y)
            end
        end
        error("not in the menu: " .. s)
    end
    local function press(s) local x, y = at(s) return click(x + 4, y) end
    local function key(k) (bindings["hub-ui-key-" .. k] or bindings["deck-key-" .. k])() advance(0.4) end
    local function up(k) return (bindings["hub-ui-key-" .. k] or bindings["deck-key-" .. k]) ~= nil end
    advance(1)
    if scenario == "menu_buttons" then
        click(X.subs, BY)
        local r = { opened = shows("}Off"), keys = up("ESC"), file_name = shows("vtt"), nameless = shows("}Subtitle file"),
            english = shows("}English"), german = shows("}German"), signs = shows("}Signs") }
        press("German")
        r.sid, r.stays = props.sid, ov.visible
        click(X.audio, BY)
        r.audio = shows("}Track 1") and not shows("}German")
        click(X.audio, BY)
        r.closed, r.keys_gone = not ov.visible, not up("ESC")
        click(X.tune, BY)
        r.tune = shows("}SPEED")
        click(W / 2, 200) -- on the picture: it only closes
        r.outside_closed = not ov.visible
        emit_result(r)
    elseif scenario == "menu_fast_clicks" then
        -- Clicking while it opens or closes never leaves it stuck.
        move(X.subs, BY)
        local fn = bindings["hub-ui-click"] or bindings["deck-click"]
        for i = 1, 20 do
            fn({ event = "down" })
            advance(0.01 * (i % 5))
            fn({ event = "up" })
            advance(0.013 * (i % 7))
        end
        advance(1)
        emit_result({ visible = ov.visible, keys = up("ESC") })
    elseif scenario == "menu_list" then
        click(X.list, BY)
        local r = { here = shows("}Name 9"), first = shows("}Name 1\n"), nameless = shows("}Episode 11") }
        r.named_x, r.unnamed_x = (at("Name 12")), (at("Episode 11"))
        press("Name 12")
        for _, m in ipairs(sent_messages) do if m[2] == "anime-hub-go" then r.went = m[3] end end
        r.closed = not ov.visible
        r.tabs = false
        set_prop("chapter-list", { { time = 0, title = "Prologue" }, { time = 90, title = "Part A" } })
        click(X.list, BY)
        r.tabs = shows("}Chapters")
        press("Chapters")
        r.chapters = shows("}Prologue")
        press("Part A")
        r.seek = seeks[#seeks]
        r.stays = ov.visible
        emit_result(r)
    elseif scenario == "menu_values" then
        -- mpv 0.42 says -2 for "as the file says", older ones -1.
        local r = {}
        local function picked(s) -- semibold is the picked one
            for line in (ov.data .. "\n"):gmatch("(.-)\n") do if line:sub(-#s - 1) == "}" .. s then return line:find("SemiBold", 1, true) ~= nil end end
        end
        props["video-aspect-override"] = -2
        click(X.tune, BY)
        r.auto = picked("Auto")
        press("4:3")
        r.set = props["video-aspect-override"]
        set_prop("video-aspect-override", 1.3333)
        advance(0.3)
        r.four_three = picked("4:3") and not picked("Auto")
        press("1.5×")
        r.speed = props.speed
        local function count(s) local n = 0 for line in (ov.data .. "\n"):gmatch("(.-)\n") do if line:sub(-#s - 1) == "}" .. s then n = n + 1 end end return n end
        advance(0.3)
        r.speed_once = count("1.5×") == 1
        set_prop("speed", 1.35)
        advance(0.3)
        r.speed_between = count("1.35×") == 1 and picked("1.35×")
        press("Fill screen")
        r.fill = props.panscan
        r.no_sharp = not shows("Sharper video") -- without its script there is no row
        set_prop("user-data/anime-hub/sharp-now", { mode = "off", no = "", own = false })
        advance(0.3)
        press("Strong")
        r.sharp = props["user-data/anime-hub/sharp"]
        set_prop("user-data/anime-hub/sharp-now", { mode = "strong", no = "HDR", own = true })
        advance(0.3)
        r.sharp_own = shows("My own") and shows("not for HDR")
        local ox, oy = at("My own")
        click(ox - 48, oy) -- Off, in this row
        r.sharp_none = props["user-data/anime-hub/sharp"]
        set_prop("user-data/anime-hub/sharp-now", { mode = "max", no = "", own = false, drawn = "medium", why = "memory" })
        advance(0.3)
        r.sharp_eased = picked("Medium") and not picked("Max") and shows("graphics memory full")
        press("60m")
        r.sleep = props["user-data/anime-hub/sleep"]
        click(X.subs, BY)
        local _, y = at("Delay")
        local x = at("0 s")
        local fn = bindings["hub-ui-click"] or bindings["deck-click"]
        move(x + 47, y)
        fn({ event = "down" })
        r.once = props["sub-delay"]
        advance(1)
        fn({ event = "up" })
        r.held = props["sub-delay"]
        advance(1)
        r.stopped = props["sub-delay"] == r.held
        click(x, y)
        r.zero = props["sub-delay"]
        ;(bindings["hub-ui-up"] or bindings["deck-up"])()
        r.wheel = props["sub-delay"]
        -- Esc while + is still held: it stops counting there.
        move(x + 47, y)
        fn({ event = "down" })
        advance(0.6)
        key("ESC")
        local there = props["sub-delay"]
        advance(1)
        r.let_go = there > r.wheel and props["sub-delay"] == there
        emit_result(r)
    elseif scenario == "menu_context" then
        local r = {}
        move(400, 100)
        emit_msg("anime-hub-menu", "mouse")
        advance(0.4)
        r.head = shows("}SEASON 1 · EPISODE 9") and shows("}Name 9")
        r.value, r.sub_closed = shows("}Subtitle file"), not shows("}Easy-read")
        local x, y = at("Subtitles")
        move(x, y)
        advance(0.4)
        r.sub_open = shows("}Easy-read")
        -- Over to the submenu across another row: it stays open.
        for i = 1, 12 do move(x + i * 22, y + i * 5) end
        advance(0.4)
        r.sub_kept = shows("}Easy-read")
        press("German")
        r.sid = props.sid
        move(at("Finish episode"))
        advance(0.4)
        r.sub_gone = not shows("}Easy-read")
        key("ESC")
        r.closed = not ov.visible
        emit_msg("anime-hub-menu") -- from a key: arrows work at once
        advance(0.4)
        key("DOWN")
        key("ENTER")
        r.key_sub = shows("}Easy-read")
        key("ESC")
        r.key_back = ov.visible and not shows("}Easy-read")
        key("UP")
        key("ENTER")
        r.pause = commands[#commands]
        r.key_closed = not ov.visible
        emit_result(r)
    elseif scenario == "menu_size" then
        -- The app's size on every screen: 1 unit is one of the app's pixels.
        local r = {}
        for i, s in ipairs({ { 1440, 1.25 }, { 1080, 1 }, { 720, 1.25 }, { 2160, 1 } }) do
            set_prop("display-hidpi-scale", s[2])
            set_prop("osd-dimensions", { w = s[1] * 16 / 9, h = s[1] })
            local k = s[1] / 720
            set_prop("mouse-pos", { x = 400 * k, y = 100 * k, hover = true })
            advance(0.03)
            emit_msg("anime-hub-menu", "mouse")
            advance(0.4)
            r["unit" .. i] = s[1] / ov.res_y
            local x, y = at("Finish episode") -- a click lands where it is drawn
            set_prop("mouse-pos", { x = x * s[1] / ov.res_y + 5, y = y * s[1] / ov.res_y, hover = true })
            advance(0.05)
            local before = #commands
            local fn = bindings["hub-ui-click"] or bindings["deck-click"]
            fn({ event = "down" }) advance(0.05) fn({ event = "up" }) advance(0.6)
            r["hit" .. i] = #commands > before and not ov.visible
        end
        emit_result(r)
    elseif scenario == "menu_glass" then
        -- The blur sits under the card, counted from the video, not the window.
        local r = {}
        set_prop("current-vo", "gpu-next")
        set_prop("glsl-shader-opts", { mine = "1" })
        set_prop("osd-dimensions", { w = W, h = 720, ml = 160, mr = 160, mt = 0, mb = 0 })
        move(400, 100)
        emit_msg("anime-hub-menu", "mouse")
        advance(0.5)
        local o = props["glsl-shader-opts"]
        r.x, r.y, r.w, r.mine = tonumber(o.ah_x), tonumber(o.ah_y), tonumber(o.ah_w), o.mine
        for _, c in ipairs(commands) do if c:find("^change%-list glsl%-shaders append .*player%-glass") then r.on = true end end
        key("ESC")
        advance(0.4)
        r.off = commands[#commands]:find("^change%-list glsl%-shaders remove .*player%-glass") ~= nil
        emit_result(r)
    elseif scenario == "menu_edges" then
        -- In every corner and window shape the card stays inside, and above
        -- the controls, which would shine through it.
        local worst = 0
        for _, w in ipairs({ 2560 * 720 / 1440, 1720, 960, 405 }) do
            W = w
            set_prop("osd-dimensions", { w = w, h = 720 })
            for _, p in ipairs({ { 3, 3 }, { w - 3, 3 }, { 3, 560 }, { w - 3, 560 } }) do
                move(p[1], p[2])
                emit_msg("anime-hub-menu", "mouse")
                advance(0.5)
                for line in (ov.data .. "\n"):gmatch("(.-)\n") do
                    if line:find("\\1c&H211C1C&", 1, true) then
                        for x, y in line:match("\\p1}(.*)"):gmatch("([%d.-]+) ([%d.-]+)") do
                            worst = math.max(worst, -tonumber(x), tonumber(x) - w, -tonumber(y), tonumber(y) - (deck and 664 or 606))
                        end
                    end
                end
                key("ESC")
            end
        end
        emit_result({ worst = worst })
    end
elseif scenario == "deck_narrow_window_keeps_seek_bar_usable" then
    local function by_z(z)
        for _, ov in ipairs(overlays) do if ov.z == z and not ov.hidden then return ov end end
    end
    local main_ov = by_z(0)
    set_prop("duration", 1440)
    set_prop("time-pos", 300)
    set_prop("demuxer-cache-state", { ["cache-duration"] = 60, ["seekable-ranges"] = { { start = 0, ["end"] = 360 } } })
    emit_event("start-file")
    emit_event("file-loaded")
    local function seek_width_at(w)
        set_prop("osd-dimensions", { w = w, h = 720 })
        advance(0.5)
        -- The seek track's background bar has 1a&HD0&, height 5, and sits on rows_y (y ~ 695.5..700.5).
        local best_w = 0
        for line in (main_ov.data or ""):gmatch("[^\n]+") do
            if line:find("1a&HD0&", 1, true) and not line:find("\\clip", 1, true) then
                local min_x, max_x, min_y, max_y = 1e9, -1e9, 1e9, -1e9
                for x, y in line:gmatch("([%-]?%d+%.?%d*) ([%-]?%d+%.?%d*)") do
                    x, y = tonumber(x), tonumber(y)
                    if y > 655 and y < 710 then
                        if x < min_x then min_x = x end
                        if x > max_x then max_x = x end
                        if y < min_y then min_y = y end
                        if y > max_y then max_y = y end
                    end
                end
                local span = max_x - min_x
                if span > best_w and (max_y - min_y) >= 4 and (max_y - min_y) <= 6 then
                    best_w = span
                end
            end
        end
        return best_w
    end
    emit_result({
        w1280 = seek_width_at(1280),
        w720 = seek_width_at(720),
        w600 = seek_width_at(600),
        w480 = seek_width_at(480),
    })
elseif scenario == "deck_top_vignette_spans_full_width" then
    local function by_z(z)
        for _, ov in ipairs(overlays) do if ov.z == z and not ov.hidden then return ov end end
    end
    local main_ov = by_z(0)
    set_prop("osd-dimensions", { w = 1280, h = 720 })
    emit_event("start-file")
    emit_event("file-loaded")
    advance(0.5)
    local min_x, max_x = 1e9, -1e9
    for line in (main_ov.data or ""):gmatch("[^\n]+") do
        if line:find("1c&H000000&", 1, true) and line:find("\\blur46", 1, true) then
            local body = line:match("\\p1}(.*){\\p0}") or ""
            for x, _ in body:gmatch("([%-]?%d+%.?%d*) ([%-]?%d+%.?%d*)") do
                x = tonumber(x)
                if x < min_x then min_x = x end
                if x > max_x then max_x = x end
            end
        end
    end
    emit_result({ min_x = min_x, max_x = max_x })
elseif scenario == "skip_pill_uses_measured_text_width" then
    local function by_z(z)
        for _, ov in ipairs(overlays) do if ov.z == z and not ov.hidden then return ov end end
    end
    local is_soft = script_path:find("player-soft", 1, true) ~= nil
    local tab_ov = by_z(is_soft and 5 or 20)
    set_prop("osd-dimensions", { w = 1280, h = 720 })
    emit_event("start-file")
    emit_event("file-loaded")
    advance(0.5)
    local function pill_width_for(label)
        emit_msg("anime-hub-skip-state", label, "1", "0")
        advance(0.7)
        -- Measure the pill's horizontal span from its drawn shape path (pos(0,0), not the local-coord icon).
        local min_x, max_x = 1e9, -1e9
        for line in (tab_ov.data or ""):gmatch("[^\n]+") do
            if line:find("\\pos(0,0)", 1, true) and line:find("\\p1}", 1, true) then
                local body = line:match("\\p1}(.*){\\p0}") or ""
                for x, _ in body:gmatch("([%-]?%d+%.?%d*) ([%-]?%d+%.?%d*)") do
                    x = tonumber(x)
                    if x < min_x then min_x = x end
                    if x > max_x then max_x = x end
                end
            end
        end
        return max_x - min_x
    end
    local wide_w = pill_width_for("Wider label test")
    local thin_w = pill_width_for("Thin iiiiiiiiii")
    emit_result({ wide_w = wide_w, thin_w = thin_w, diff = wide_w - thin_w })
elseif scenario == "seek_dot_does_not_grow_on_hover" then
    local function by_z(z)
        for _, ov in ipairs(overlays) do if ov.z == z and not ov.hidden then return ov end end
    end
    local main_ov = by_z(0)
    set_prop("osd-dimensions", { w = 1280, h = 720 })
    set_prop("duration", 1440)
    set_prop("time-pos", 720)
    emit_event("start-file")
    emit_event("file-loaded")
    advance(0.5)
    local function dot_diameter(cy_lo, cy_hi)
        -- Find the solid white circle on the seek bar (1c&HFFFFFF&, no clip, no blur, small square bbox).
        local best = 0
        for line in (main_ov.data or ""):gmatch("[^\n]+") do
            if line:find("1c&HFFFFFF&", 1, true) and line:find("\\p1}", 1, true)
                and not line:find("\\clip", 1, true) and not line:find("\\blur", 1, true) then
                local body = line:match("\\p1}(.*){\\p0}") or ""
                local min_x, max_x, min_y, max_y = 1e9, -1e9, 1e9, -1e9
                for x, y in body:gmatch("([%-]?%d+%.?%d*) ([%-]?%d+%.?%d*)") do
                    x, y = tonumber(x), tonumber(y)
                    if x < min_x then min_x = x end
                    if x > max_x then max_x = x end
                    if y < min_y then min_y = y end
                    if y > max_y then max_y = y end
                end
                local w, h = max_x - min_x, max_y - min_y
                local cy = (min_y + max_y) / 2
                if cy >= cy_lo and cy <= cy_hi and math.abs(w - h) < 1 and w >= 7 and w <= 20 then
                    if w > best then best = w end
                end
            end
        end
        return best
    end
    local is_soft = script_path:find("player-soft", 1, true) ~= nil
    local bar_y = is_soft and 625 or 698
    set_prop("mouse-pos", { x = 640, y = 300, hover = true })
    advance(0.2)
    local rest_d = dot_diameter(bar_y - 4, bar_y + 4)
    set_prop("mouse-pos", { x = 640, y = bar_y, hover = true })
    advance(0.4)
    local hover_d = dot_diameter(bar_y - 4, bar_y + 4)
    emit_result({
        rest_d = rest_d,
        hover_d = hover_d,
    })
elseif scenario == "skip_pill_hides_and_the_mouse_wakes_it" then
    -- player-open.md (TODO 216): the look's skip button goes after 8 s, stays
    -- while hovered, and the mouse (the look's anime-hub-skip-wake) brings it back.
    emit_msg("anime-hub-skip-look")
    emit_event("start-file")
    emit_msg("anime-hub-segments", '{"segments":[{"kind":"op","start":5,"end":95}]}')
    set_prop("time-pos", 10)
    local first = last_state()
    advance(7.9)
    local at_7_9 = last_state()
    advance(0.2)
    local at_8_1 = last_state()
    emit_msg("anime-hub-skip-wake")
    local woken = last_state()
    emit_msg("anime-hub-skip-hover", "1")
    advance(12)
    local hovered_12 = last_state()
    emit_msg("anime-hub-skip-hover", "0")
    advance(1.1)
    emit_result({ first = first, at_7_9 = at_7_9, at_8_1 = at_8_1, woken = woken,
        hovered_12 = hovered_12, left = last_state() })
elseif scenario == "ending_pill_finishes_the_episode" then
    -- An ending that runs to the end is "Finish episode", and its click
    -- quits mpv as finished (the hub marks it watched).
    local raw = "ending-finish"
    json_values[raw] = { segments = { { kind = "ed", start = 1300, ["end"] = 1440, finish = true } } }
    emit_event("start-file")
    emit_msg("anime-hub-segments", raw)
    set_prop("osd-dimensions", { w = 1280, h = 720 })
    set_prop("time-pos", 1310)
    local text = shown_text()
    emit_msg("anime-hub-skip-click")
    emit_result({ finish_label = text:find("Finish episode", 1, true) ~= nil,
        skip_label = text:find("Skip ending", 1, true) ~= nil, quits = quits, seeks = #seeks })
elseif scenario == "start_is_told" then
    local real, told = io.open, {}
    os.getenv = function() return "/run/x.skip" end
    io.open = function(path, how) told[#told + 1] = path:match("[^.]*$") .. how return { close = function() end } end
    hooks.on_preloaded()
    set_prop("current-vo", "null") set_prop("vo-configured", true) -- it waits hidden
    local hidden = table.concat(told, " ")
    set_prop("current-vo", "gpu-next")
    io.open = real
    emit_result({ hidden = hidden, shown = table.concat(told, " ") })
elseif scenario == "auto_skip_jumps_and_says_so" then
    local raw = "auto-op"
    json_values[raw] = { segments = { { kind = "op", start = 5, ["end"] = 95, auto = true } } }
    emit_event("start-file")
    emit_msg("anime-hub-segments", raw)
    set_prop("osd-dimensions", { w = 1280, h = 720 })
    set_prop("time-pos", 10)
    local said = shown_text():find("Skipped opening", 1, true) ~= nil
    advance(2)
    emit_result({ seek = table.concat(seeks, " "), said = said, gone = not any_overlay_visible() })
else
    error("unknown scenario: " .. tostring(scenario))
end
"""


@unittest.skipUnless(LUA, "needs luajit or lua on PATH")
class PlayerAutoHideTests(unittest.TestCase):
    def run_scenario(self, script_name, scenario):
        proc = subprocess.run(
            [LUA, "-", str(MPV_DIR / script_name), scenario],
            input=HARNESS,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        return json.loads(proc.stdout.strip().splitlines()[-1])

    def test_controls_hide_when_mouse_pos_arrives_before_1440p_osd_dimensions(self):
        """A 1440p cursor at y=800 (middle of screen) looked like y=800 >= 606
        when scale was still 1, locking the controls open until a mouse nudge."""
        for script in ("player-soft.lua", "player-deck.lua"):
            with self.subTest(script):
                res = self.run_scenario(script, "mouse_before_1440p_scale")
                self.assertTrue(res["visible_soon"])
                self.assertFalse(res["visible_after"])
                self.assertEqual(res["sub_pos"], 100)
                self.assertFalse(res["bound"])
                self.assertTrue(res["window_dragging"])

    def test_controls_hide_when_mouse_moves_before_scale_updates(self):
        for script in ("player-soft.lua", "player-deck.lua"):
            with self.subTest(script):
                res = self.run_scenario(script, "mouse_moved_before_1440p_scale")
                self.assertTrue(res["visible_soon"])
                self.assertFalse(res["visible_after"])
                self.assertEqual(res["sub_pos"], 100)
                self.assertFalse(res["bound"])
                self.assertTrue(res["window_dragging"])

    def test_resting_cursor_in_bottom_zone_hides_until_user_moves_mouse(self):
        """Opening the next episode with the cursor still parked where Skip or
        Episodes was clicked must not pin the controls open forever."""
        for script in ("player-soft.lua", "player-deck.lua"):
            with self.subTest(script):
                res = self.run_scenario(script, "resting_cursor_in_bottom_zone_on_startup")
                self.assertTrue(res["visible_soon"])
                self.assertFalse(res["visible_after_rest"])
                self.assertFalse(res["bound_after_rest"])
                self.assertTrue(res["dragging_after_rest"])
                self.assertTrue(res["visible_while_active_hover"])
                self.assertFalse(res["visible_after_leave_zone"])

    def test_prepared_ahead_episode_hides_after_unpause(self):
        for script in ("player-soft.lua", "player-deck.lua"):
            with self.subTest(script):
                res = self.run_scenario(script, "ahead_unpause_autohide")
                self.assertTrue(res["visible_while_paused"])
                self.assertFalse(res["visible_after_unpause"])
                self.assertEqual(res["sub_pos"], 100)

    def test_reentering_window_onto_bottom_bar_keeps_controls_open(self):
        for script in ("player-soft.lua", "player-deck.lua"):
            with self.subTest(script):
                res = self.run_scenario(script, "leave_and_reenter_bottom_bar")
                self.assertTrue(res["visible_after_reenter"])

    def test_fullscreen_close_button_rescales_with_osd_dimensions(self):
        res = self.run_scenario("player-mouse.lua", "close_button_before_1440p_scale")
        self.assertFalse(res["visible_after"])
        self.assertFalse(res["close_bound"])

    def test_close_button_in_a_window_too(self):
        res = self.run_scenario("player-mouse.lua", "close_button_in_a_window")
        self.assertEqual(res, {
            "middle_visible": False, "middle_bound": False,
            # A press on the X must not start moving the window.
            "corner_visible": True, "corner_bound": True, "corner_dragging": False,
            "left_visible": False, "left_bound": False, "left_dragging": True,
            "small_bound": True, "quits": 1})

    def test_playhead_glow_not_cut_by_skip_pill(self):
        """The skip pill's taper cut the seek bar with a straight clip, and
        the playhead's glow with it: a hard vertical seam beside Finish episode."""
        res = self.run_scenario("player-soft.lua", "playhead_beside_skip_pill")
        self.assertTrue(res["glow"])
        self.assertFalse(res["glow_cut"])
        self.assertFalse(res["glow_under_pill"])

    def test_seek_bar_runs_into_skip_pill_without_notch(self):
        """A bar piece ending just short of the skip pill's taper left a dark
        notch beside it (round cap, gap, taper)."""
        res = self.run_scenario("player-soft.lua", "bar_meets_skip_pill")
        self.assertGreater(res["checked"], 50)
        self.assertEqual(res["notches"], "")

    def test_skip_keys_jump_by_skip_length(self):
        res = self.run_scenario("player-mouse.lua", "skip_keys_follow_skip_length")
        self.assertEqual((res["back"], res["forward"]), ("LEFT", "RIGHT"))  # bound though not moved
        self.assertFalse(res["pause"])  # other untouched keys stay mpv's own
        self.assertEqual(res["moved_back"], "a")
        self.assertEqual(res["seeks"], "-30 30 -30")

    def test_moved_keys_and_wheel_show_osd(self):
        res = self.run_scenario("player-mouse.lua", "moved_keys_use_osd_auto")
        self.assertEqual(
            res["commands"].split("|"),
            [
                "osd-auto multiply speed 1.1",
                "osd-auto multiply speed 0.9090909",
                "osd-auto set speed 1",
                "script-message anime-hub-menu",
                "osd-auto add volume 5",
            ],
        )

    def test_moved_keys_notify_custom_hud_when_active(self):
        res = self.run_scenario("player-mouse.lua", "moved_keys_notify_custom_hud")
        self.assertEqual(
            res["hud_msgs"].split("|"),
            ["speed", "seek 10", "jump 30%", "msg shot Screenshot saved", "volume"],
        )

    def test_custom_hud_lifecycle_in_both_looks(self):
        for script in ("player-soft.lua", "player-deck.lua"):
            with self.subTest(script):
                res = self.run_scenario(script, "custom_hud_lifecycle")
                self.assertEqual(res["osd_level"], 0)
                self.assertTrue(res["hud_flag"])
                self.assertFalse(res["startup_visible"])
                self.assertTrue(res["speed_visible"])
                self.assertTrue(res["speed_has_val"])
                self.assertTrue(res["speed_hidden_after"])
                self.assertTrue(res["seek_stacked"])
                self.assertTrue(res["seek_has_clock"])
                self.assertTrue(res["vol_has_pct"])
                self.assertTrue(res["mute_has_lbl"])
                self.assertFalse(res["natural_chapter_visible"])
                self.assertTrue(res["msg_has_easyread"])
                self.assertTrue(res["hidden_at_end"])
                if script == "player-soft.lua":
                    # Float uses directional left/right echoes for skips.
                    self.assertGreater(res["seek_fwd_x"], 900)
                    self.assertLess(res["seek_back_x"], 350)

    def test_hud_keeps_track_message_with_easy_read_on_from_settings(self):
        for script in ("player-soft.lua", "player-deck.lua"):
            with self.subTest(script):
                res = self.run_scenario(script, "hud_easyread_from_settings")
                self.assertTrue(res["off_says_off"])
                self.assertFalse(res["off_says_on"])
                self.assertTrue(res["on_says_track"])
                self.assertFalse(res["on_says_off"])

    def test_hud_still_answers_v_on_picture_subs_with_easy_read_on(self):
        for script in ("player-soft.lua", "player-deck.lua"):
            with self.subTest(script):
                self.assertTrue(self.run_scenario(script, "hud_easyread_picture_subs")["says_off"])

    def test_names_escaped_for_libass_and_soft_text_has_shadow(self):
        for script in ("player-soft.lua", "player-deck.lua"):
            with self.subTest(script):
                res = self.run_scenario(script, "names_escaped")
                self.assertTrue(res["shown"])
                self.assertTrue(res["zw_escaped"])
                self.assertFalse(res["doubled"])
                # \shadow is not an ASS tag (libass reads \shad + "ow1" = 0).
                self.assertFalse(res["shadow_tag"])

    def test_top_subtitles_step_below_the_title_while_controls_show(self):
        for script, lift in (("player-deck.lua", 8), ("player-soft.lua", 15)):
            with self.subTest(script=script):
                res = self.run_scenario(script, "top_subs_step_below_the_title")
                self.assertEqual(res["text"], f"100 {34 + int(lift * 7.2 + .5)} {lift}")
                self.assertEqual(res["styled"], f"{100 - lift} 34 0")
                self.assertEqual(res["again"], res["text"])
                self.assertEqual(res["home"], "100 34 0")

    def test_sub_pos_moved_while_controls_up_survives_hide(self):
        for script in ("player-soft.lua", "player-deck.lua"):
            with self.subTest(script):
                res = self.run_scenario(script, "sub_pos_moved_while_lifted")
                self.assertTrue(res["visible_lifted"])
                self.assertEqual(res["after_move"], 98)
                self.assertTrue(res["lifted_again"])
                self.assertEqual(res["after_plain"], 98)

    def run_dock(self, w, h):
        proc = subprocess.run(
            [LUA, "-", str(MPV_DIR / "player-deck.lua"), "deck_dock_layout", str(w), str(h)],
            input=HARNESS, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        return json.loads(proc.stdout.strip().splitlines()[-1])

    def test_deck_wide_dock_stays_one_row(self):
        """L1-4: at 1280 OSD px the dock is one row, exactly as before:
        seek bar between the clocks, buttons around it, tab on its top edge."""
        res = self.run_dock(1920, 1080)
        self.assertEqual(res["top_n"], 0)             # nothing above the dock
        # Old geometry: track_x 280.4, track_w 545.2 (with "+00:40" loaded),
        # hit zone 6 px wider each side.
        self.assertEqual((res["row_lo"], res["row_hi"]), (276, 830))
        self.assertTrue(res["play"])
        self.assertTrue(res["loaded_label"])
        self.assertTrue(res["remaining"])
        self.assertTrue(560 < res["bubble_y"] < 676)
        self.assertAlmostEqual(res["tab_bottom"], 676, delta=1)

    def test_deck_narrow_dock_puts_seek_bar_on_its_own_row(self):
        """L1-4: half-screen (960x1080 → 640 OSD px) and 4:3 windows stack the
        seek bar on its own row above the buttons; it stays wide and usable."""
        for w, h in ((960, 1080), (1440, 1080), (1000, 1080)):
            with self.subTest(f"{w}x{h}"):
                res = self.run_dock(w, h)
                osd_w = 720 * w // h
                width = res["top_hi"] - res["top_lo"]
                self.assertGreater(width, osd_w * 0.6)    # 640 → ~420 px bar
                self.assertLess(res["top_lo"], 100)
                self.assertGreater(res["top_hi"], osd_w - 160)
                self.assertEqual(res["row_n"], 0)         # buttons row never seeks
                self.assertTrue(res["play"])
                self.assertTrue(res["loaded_label"])
                self.assertTrue(res["remaining"])
                self.assertTrue(560 < res["bubble_y"] < 648)  # above the 2-row dock
                self.assertAlmostEqual(res["tab_bottom"], 648, delta=1)

    def test_hud_answers_mpv_only_keys_and_stays_quiet_for_menus(self):
        """L1-6: osd-level 0 stays, the HUD says sub delay, A-B loop and aspect;
        startup restores and the looks' own menu changes stay quiet."""
        for script in ("player-soft.lua", "player-deck.lua"):
            with self.subTest(script):
                res = self.run_scenario(script, "hud_mpv_only_actions")
                self.assertFalse(res["startup_visible"])
                for k in ("d1", "d2", "d0", "a1", "a2", "a3", "r1", "r0"):
                    self.assertTrue(res[k], k)
                self.assertTrue(res["delay_changed"])
                self.assertTrue(res["delay_menu_quiet"])
                self.assertTrue(res["aspect_changed"])
                self.assertTrue(res["aspect_menu_quiet"])

    def test_standalone_skip_pill_rescales_hover_with_osd_dimensions(self):
        res = self.run_scenario("skip-credits.lua", "skip_pill_before_1440p_scale")
        self.assertTrue(res["visible_soon"])
        self.assertFalse(res["visible_after"])

    def test_fullscreen_disables_builtin_dragging_and_windowed_scales_deadzone(self):
        res = self.run_scenario("player-mouse.lua", "dragging_toggles_with_fullscreen")
        self.assertFalse(res["fs_drag"])
        self.assertEqual(res["fs_deadzone"], 24)
        self.assertTrue(res["win_drag"])
        self.assertEqual(res["win_deadzone"], 24)
        self.assertFalse(res["fs_drag_again"])
        self.assertEqual(res["win_1080_deadzone"], 18)

    def test_dragging_sync_respects_user_mpv_conf(self):
        res = self.run_scenario("player-mouse.lua", "dragging_respects_user_mpv_conf")
        self.assertFalse(res["fs_drag"])
        self.assertFalse(res["win_drag"])
        self.assertEqual(res["win_deadzone"], 40)

    def test_dragging_sync_noop_on_older_mpv(self):
        res = self.run_scenario("player-mouse.lua", "dragging_safe_on_older_mpv")
        self.assertTrue(res["drag_is_nil"])
        self.assertTrue(res["deadzone_is_nil"])

    def test_left_click_splits_fullscreen_and_windowed(self):
        res = self.run_scenario("player-mouse.lua", "click_splits_fullscreen_and_windowed")
        self.assertTrue(res["fs_bound"])
        self.assertFalse(res["fs_drag"])
        self.assertTrue(res["win_unbound"])
        self.assertTrue(res["win_own_drag"])
        self.assertTrue(res["win_menu_bound"])
        self.assertFalse(res["win_menu_drag"])
        self.assertTrue(res["menu_sent"])
        self.assertTrue(res["fallback_shared"])
        self.assertFalse(res["fallback_drag"])

    def test_float_fade_uses_smooth_apple_curve(self):
        res = self.run_scenario("player-soft.lua", "soft_fade_uses_smooth_curve")
        self.assertGreaterEqual(res["in_alphas"], 15)
        self.assertGreaterEqual(res["out_alphas"], 15)
        self.assertEqual(res["full_alpha"], "3C")
        self.assertTrue(res["hidden_after"])
        self.assertGreater(res["mid_alpha"], 0x3C)
        self.assertLess(res["mid_alpha"], 0xFF)
        self.assertLessEqual(res["max_alpha_on_reverse"], res["mid_alpha"] + 2)
        self.assertTrue(res["visible_after_reverse"])

    def test_float_taper_brightens_on_seek_bar_hover(self):
        res = self.run_scenario("player-soft.lua", "soft_taper_follows_bar_hover")
        self.assertLess(res["hover_alpha"], res["idle_alpha"])

    def test_chapters_menu_omits_synthetic_episode_marker(self):
        for script in ("player-soft.lua", "player-deck.lua"):
            with self.subTest(script):
                res = self.run_scenario(script, "chapters_menu_hides_synthetic_episode")
                self.assertTrue(res["has_prologue"])
                self.assertTrue(res["has_opening"])
                self.assertTrue(res["has_ending"])
                self.assertFalse(res["has_episode"])

    def in_both(self, scenario):
        for script in ("player-soft.lua", "player-deck.lua"):
            with self.subTest(script):
                yield self.run_scenario(script, scenario)

    def test_menu_opens_from_its_button_and_names_tracks(self):
        for res in self.in_both("menu_buttons"):
            for k in ("opened", "keys", "nameless", "english", "german", "signs", "stays", "audio", "closed", "keys_gone", "tune", "outside_closed"):
                self.assertTrue(res[k], k)
            self.assertFalse(res["file_name"])  # a file's name is no language
            self.assertEqual(res["sid"], 3)

    def test_menu_survives_fast_clicks(self):
        for res in self.in_both("menu_fast_clicks"):
            self.assertEqual((res["visible"], res["keys"]), (False, False))

    def test_menu_lists_episodes_and_chapters(self):
        for res in self.in_both("menu_list"):
            self.assertTrue(res["here"])
            self.assertFalse(res["first"])  # it opens on the one playing
            self.assertTrue(res["nameless"])
            self.assertEqual((res["went"], res["closed"]), ("e12", True))
            self.assertTrue(res["tabs"] and res["chapters"] and res["stays"])
            self.assertEqual(res["seek"], "90")

    def test_menu_values_show_and_set_what_mpv_has(self):
        for res in self.in_both("menu_values"):
            self.assertTrue(res["auto"] and res["four_three"])
            self.assertEqual((res["set"], res["speed"], res["fill"]), ("4:3", 1.5, "1"))
            self.assertTrue(res["speed_once"] and res["speed_between"], "the speed stands once, under the knob")
            self.assertTrue(res["no_sharp"] and res["sharp_own"] and res["sharp_eased"])
            self.assertEqual(res["sharp_none"], "none 2", "with shaders of their own, Off takes those out, too")
            self.assertEqual(res["sharp"], "strong 1")
            self.assertAlmostEqual(res["sleep"], 60, delta=0.01)
            self.assertAlmostEqual(res["once"], 0.05)
            self.assertGreater(res["held"], 0.3)
            self.assertTrue(res["stopped"])
            self.assertEqual(res["zero"], 0)
            self.assertAlmostEqual(res["wheel"], 0.05)
            self.assertTrue(res["let_go"])

    def test_right_click_card_and_its_submenus(self):
        for res in self.in_both("menu_context"):
            for k in ("head", "value", "sub_closed", "sub_open", "sub_kept", "sub_gone", "closed", "key_sub", "key_back", "key_closed"):
                self.assertTrue(res[k], k)
            self.assertEqual((res["sid"], res["pause"]), (3, "cycle pause"))

    def test_the_menus_have_the_apps_size_on_every_screen(self):
        for res in self.in_both("menu_size"):
            for i, unit in enumerate((1.25, 1, 1, 1.8), 1):  # small windows and unscaled TVs have limits
                self.assertAlmostEqual(res[f"unit{i}"], unit, delta=0.01)
                self.assertTrue(res[f"hit{i}"], i)

    def test_the_blur_follows_the_video_past_black_bars(self):
        for res in self.in_both("menu_glass"):
            self.assertEqual((res["x"], res["y"], res["w"], res["mine"]), (240, 100, 272, "1"))
            self.assertTrue(res["on"] and res["off"])

    def test_an_episode_without_a_title_lines_up_with_the_others(self):
        for res in self.in_both("menu_list"):
            self.assertEqual(res["named_x"], res["unnamed_x"])

    def test_right_click_card_stays_inside_the_window(self):
        for res in self.in_both("menu_edges"):
            self.assertLessEqual(res["worst"], 0)

    def test_narrow_dock_window_keeps_seek_bar_usable(self):
        res = self.run_scenario("player-deck.lua", "deck_narrow_window_keeps_seek_bar_usable")
        self.assertGreater(res["w1280"], 450)
        self.assertGreaterEqual(res["w720"], 140)
        self.assertGreaterEqual(res["w600"], 140)
        self.assertGreaterEqual(res["w480"], 100)

    def test_dock_top_vignette_spans_full_width(self):
        res = self.run_scenario("player-deck.lua", "deck_top_vignette_spans_full_width")
        self.assertLessEqual(res["min_x"], 0)
        self.assertGreaterEqual(res["max_x"], 1280)

    def test_skip_pill_uses_measured_text_width(self):
        for script in ("player-deck.lua", "player-soft.lua"):
            with self.subTest(script):
                res = self.run_scenario(script, "skip_pill_uses_measured_text_width")
                # Both labels are ~15-16 chars, so #text*6.2 would be nearly equal,
                # whereas the ruler reports 140 vs 52 (88 px difference).
                self.assertGreater(res["diff"], 70)
                self.assertLess(res["diff"], 105)

    def test_seek_dot_stays_steady_size_on_hover(self):
        deck = self.run_scenario("player-deck.lua", "seek_dot_does_not_grow_on_hover")
        self.assertAlmostEqual(deck["rest_d"], 10.0, delta=0.5)
        self.assertAlmostEqual(deck["hover_d"], 10.0, delta=0.5)
        soft = self.run_scenario("player-soft.lua", "seek_dot_does_not_grow_on_hover")
        self.assertAlmostEqual(soft["hover_d"], 10.0, delta=0.5)

    def test_skip_pill_hides_after_8_s_and_the_mouse_brings_it_back(self):
        res = self.run_scenario("skip-credits.lua", "skip_pill_hides_and_the_mouse_wakes_it")
        self.assertEqual(res["first"], "Skip opening|1|0")
        self.assertEqual(res["at_7_9"], "Skip opening|1|0")
        self.assertEqual(res["at_8_1"], "|0|1")  # gone, and the look may wake it
        self.assertEqual(res["woken"], "Skip opening|1|0")
        self.assertEqual(res["hovered_12"], "Skip opening|1|0")  # a hovered button stays
        self.assertEqual(res["left"], "|0|1")  # and goes a second after the mouse left

    def test_an_ending_to_the_end_is_finish_episode(self):
        res = self.run_scenario("skip-credits.lua", "ending_pill_finishes_the_episode")
        self.assertTrue(res["finish_label"])
        self.assertFalse(res["skip_label"])
        self.assertEqual(res["quits"], 1)
        self.assertEqual(res["seeks"], 0)

    def test_the_start_is_told_step_by_step(self):
        """Opened, then its window; one that waits hidden has no window yet (Decision 152)."""
        res = self.run_scenario("skip-credits.lua", "start_is_told")
        self.assertEqual((res["hidden"], res["shown"]), ("openw", "openw shownw"))

    def test_auto_skip_jumps_past_and_says_so_briefly(self):
        res = self.run_scenario("skip-credits.lua", "auto_skip_jumps_and_says_so")
        self.assertEqual(res["seek"], "95")
        self.assertTrue(res["said"])
        self.assertTrue(res["gone"])


@unittest.skipUnless(LUA, "needs luajit or lua on PATH")
class SlideCurveTests(unittest.TestCase):
    """The skip tab and close button slide on Apple's sheet curve,
    cubic-bezier(.32, .72, 0, 1); apple() is written in three scripts
    (player-open.md), so each copy is checked against the curve."""

    POINTS = [i / 20 for i in range(21)]

    @staticmethod
    def bezier(x, x1=0.32, y1=0.72, x2=0.0, y2=1.0):
        def at(t, a, b):
            return 3 * (1 - t) ** 2 * t * a + 3 * (1 - t) * t ** 2 * b + t ** 3
        lo, hi = 0.0, 1.0
        for _ in range(60):
            mid = (lo + hi) / 2
            if at(mid, x1, x2) < x:
                lo = mid
            else:
                hi = mid
        return at((lo + hi) / 2, y1, y2)

    def values(self, name):
        import re
        src = (MPV_DIR / name).read_text(encoding="utf-8")
        m = re.search(r"local function curve_x.*?\nlocal function apple\(x\)\n.*?\nend\n", src, re.S)
        self.assertIsNotNone(m, f"{name}: apple() not found")
        lua = m[0] + "for _, x in ipairs({%s}) do print(string.format('%%.6f', apple(x))) end\n" % ", ".join(map(str, self.POINTS))
        proc = subprocess.run([LUA, "-"], input=lua, capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return [float(v) for v in proc.stdout.split()]

    def test_every_copy_is_the_sheet_curve(self):
        want = [self.bezier(x) for x in self.POINTS]
        for name in ("player-deck.lua", "player-soft.lua", "player-mouse.lua"):
            with self.subTest(script=name):
                got = self.values(name)
                self.assertEqual(len(got), len(want))
                self.assertAlmostEqual(got[0], 0.0, delta=1e-3)
                self.assertAlmostEqual(got[-1], 1.0, delta=1e-3)
                self.assertEqual(got, sorted(got))  # never runs back
                for g, w in zip(got, want):
                    self.assertAlmostEqual(g, w, delta=2e-3)
                self.assertGreater(got[5], 0.6)  # a quarter in, most of the way there: fast out, soft landing


if __name__ == "__main__":
    unittest.main()
