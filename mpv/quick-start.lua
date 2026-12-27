-- Anime Hub: normal video starts through OpenGL (Decision 138).
-- NVIDIA's driver takes about half a second to set up Vulkan, mpv's own
-- first choice, before every first picture; OpenGL takes a tenth of that and
-- draws just as fast after. Its output is 8-bit only, so HDR and 10-bit video
-- keep Vulkan, and so does a video nobody could tell anything about.
-- The hub loads this only where it helps (animehub/gpu.py). A gpu-api or
-- gpu-context of the user's own wins.
local o = { plain = false } -- plain: the hub looked at this file, and it is 8-bit SDR
require("mp.options").read_options(o, "animehub-quick")

local PLAIN = { yuv420p = true, yuvj420p = true, nv12 = true }
local before = nil -- gpu-api as it was, while OpenGL is on
local first = true

local function unset(name)
    local v = mp.get_property(name)
    return v == nil or v == "" or v == "auto"
end

-- A stream tells its format here, before the window opens; a file doesn't.
local function plain_video()
    for _, t in ipairs(mp.get_property_native("track-list") or {}) do
        if t.type == "video" and not t.albumart and t["dolby-vision-profile"] == nil then
            return PLAIN[t["format-name"]] or (t["format-name"] == nil and o.plain)
        end
    end
    return false
end

mp.add_hook("on_preloaded", 50, function()
    if not first then return end -- the window is open by now
    first = false
    if unset("gpu-api") and unset("gpu-context") and plain_video() then
        local was = mp.get_property("gpu-api") or ""
        -- Vulkan stays second, for a system where OpenGL doesn't open. An mpv
        -- too old for a list refuses it, and nothing changes.
        if mp.set_property("gpu-api", "opengl,vulkan") then before = was end
    end
end)

local function deep(p)
    local f = p["hw-pixelformat"] or p.pixelformat or ""
    return p.gamma == "pq" or p.gamma == "hlg" or f:find("p1[0246]") ~= nil or f:find("^p%d1[0246]") ~= nil
end

-- What really gets decoded has the last word (also for a file opened later in
-- the same window): mpv makes its window again with Vulkan.
mp.observe_property("video-params", "native", function(_, p)
    if before and p and deep(p) then
        mp.set_property("gpu-api", before)
        before = nil
    end
end)
