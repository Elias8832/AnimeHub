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

local function any_binding(prefix)
    for name, _ in pairs(bindings) do
        if name:sub(1, #prefix) == prefix then return true end
    end
    return false
end

_G.mp = {
    get_time = function() return now end,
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
        end
    end,
    command = function() end,
    create_osd_overlay = function()
        local ov = { visible = false, data = "", z = 0, hidden = false }
        function ov:update()
            if not self.hidden then self.visible = (self.data or "") ~= "" end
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
        file_info = function() return nil end,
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
        key("RIGHT")                                  -- into the submenu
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
    -- Subtitles submenu rows: None, then the Delay slider.
    local delay_changed, delay_data = via_menu(2, 2, "sub-delay")
    -- Video submenu: the Shape picker first (Auto → 16:9).
    local aspect_changed, aspect_data = via_menu(5, 1, "video-aspect-override", 16 / 9)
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


if __name__ == "__main__":
    unittest.main()
