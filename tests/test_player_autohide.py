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
    local main_ov = by_z(0)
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
    for _ = 1, 6 do down() end
    enter()
    advance(0.05)
    local data = (main_ov.data or "") .. "\n"
    emit_result({
        has_prologue = data:find("}Prologue\n", 1, true) ~= nil,
        has_opening = data:find("}Opening\n", 1, true) ~= nil,
        has_ending = data:find("}Ending\n", 1, true) ~= nil,
        has_episode = data:find("}Episode\n", 1, true) ~= nil,
    })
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
                    if y > 685 and y < 710 then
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
