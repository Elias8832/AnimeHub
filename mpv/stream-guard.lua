-- Anime Hub: detect skipped HLS segments on online streams so keep-ready.lua
-- never reuses a RAM cache with a hole baked in.
--
-- HTTP 429 / 5xx backoff is handled natively by streaming.py's FFmpeg
-- stream-lavf-o reconnect flags (with --curl-enabled=no on mpv 0.42+). This
-- script stays hands-off on cache-secs so preloading works both while playing
-- and while paused, and flags user-data/anime-hub/stream-hole if FFmpeg ever
-- still skips a segment (e.g., permanent 404 or prolonged outage).
local holes = 0

mp.add_hook("on_load", 10, function()
    holes = 0
    mp.set_property_bool("user-data/anime-hub/stream-hole", false)
    mp.set_property_number("user-data/anime-hub/stream-holes", 0)
end)

mp.enable_messages("warn")
mp.register_event("log-message", function(ev)
    if type(ev) ~= "table" or type(ev.text) ~= "string" then return end
    local p = ev.prefix or ""
    if p ~= "ffmpeg" and p ~= "ffmpeg/demuxer" and p ~= "curl" and p ~= "stream" then return end
    local t = ev.text
    if t:find("failed too many times, skipping", 1, true) or t:find("Stream ends prematurely", 1, true) then
        holes = holes + 1
        mp.set_property_bool("user-data/anime-hub/stream-hole", true)
        mp.set_property_number("user-data/anime-hub/stream-holes", holes)
    end
end)
