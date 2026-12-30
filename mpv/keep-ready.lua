-- Anime Hub: an online episode closed before its end stays ready
-- (Decision 141). Closing takes the window away and pauses, but mpv keeps what
-- it has loaded, so opening the episode again shows it at once, at the same
-- spot. The hub is told through a file (marker .. ".kept"), counts the session
-- as ended, and answers; without an answer, or when nobody comes back in time,
-- mpv quits as it always did.
local ANSWER = 6
local kept, was, waiting = false, {}, nil

local function quit() mp.commandv("quit") end

local function marker_path()
    local marker = os.getenv("ANIME_HUB_SKIP_MARKER")
    local sock = mp.get_property("input-ipc-server")
    if (not marker or marker == "") and sock and sock ~= "" then marker = sock .. ".skip" end
    return marker ~= "" and marker or nil
end

-- Not its first seconds, and not its end: that episode is finished.
local function worth_it()
    local pos, dur = mp.get_property_number("time-pos"), mp.get_property_number("duration")
    return pos and dur and pos > 5 and dur - pos > 30 and pos / dur < 0.85
        and not mp.get_property_bool("eof-reached")
        and not mp.get_property_bool("user-data/anime-hub/stream-hole")
        and mp.get_property("audio-exclusive") ~= "yes" and mp.del_property ~= nil
end

local function wait(seconds)
    if waiting then waiting:kill() end
    waiting = seconds and mp.add_timeout(seconds, quit) or nil
end

local function close()
    if kept then return end
    local marker = worth_it() and marker_path()
    local f = marker and io.open(marker .. ".kept", "w")
    if not f then return quit() end
    kept = true
    mp.set_property_bool("pause", true)
    f:close() -- before the window goes, which takes a moment: a quick click finds it
    was = {}
    for name, value in pairs({ vo = "null", ["force-window"] = "no", ["cache-secs"] = 30, ["demuxer-readahead-secs"] = 30 }) do
        was[name] = mp.get_property_native(name)
        mp.set_property(name, tostring(value))
    end
    -- What was asked of the hub in this session isn't asked again in the next.
    for _, name in ipairs({ "sleep", "audio", "easyread" }) do mp.del_property("user-data/anime-hub/" .. name) end
    wait(ANSWER)
end

mp.register_script_message("anime-hub-close", close)
mp.register_script_message("anime-hub-kept", function(seconds)
    if kept then wait(tonumber(seconds) or 300) end
end)
mp.register_script_message("anime-hub-back", function()
    if not kept then return end
    kept = false
    wait(nil)
    mp.set_property_bool("window-minimized", false)
    for name, value in pairs(was) do
        if name ~= "vo" then mp.set_property_native(name, value) end
    end
    mp.set_property_native("vo", was.vo)
    mp.set_property_bool("pause", false)
end)

-- Every key that quits, the window's own close button too (CLOSE_WIN): mpv's
-- and input.conf's. A key something else took over is left alone.
local names = {}
local function take_keys()
    for _, name in ipairs(names) do mp.remove_key_binding(name) end
    names = {}
    local top = {}
    for _, b in ipairs(mp.get_property_native("input-bindings") or {}) do
        local t = top[b.key]
        if b.priority >= 0 and not b.cmd:find(mp.get_script_name(), 1, true) and (not t or b.priority >= t.priority) then top[b.key] = b end
    end
    for key, b in pairs(top) do
        if b.cmd:match("^quit$") or b.cmd:match("^quit%-watch%-later$") then
            names[#names + 1] = "hub-keep-" .. #names
            mp.add_forced_key_binding(key, names[#names], close)
        end
    end
end
mp.register_event("file-loaded", take_keys)
-- The hub's own keys arrive with this (player-mouse.lua): "q" may be switched off there.
mp.register_script_message("anime-hub-info", function() mp.add_timeout(0.1, take_keys) end)

mp.set_property_bool("user-data/anime-hub/keeps", true)
