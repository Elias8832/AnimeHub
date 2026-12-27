-- Anime Hub: normal video starts through OpenGL (Decision 138).
-- NVIDIA's driver takes about half a second to set up Vulkan, mpv's own
-- first choice, before every first picture; OpenGL takes a tenth of that and
-- draws just as fast after. Its output is 8-bit only, so HDR and 10-bit video
-- keep Vulkan, and so does a video nobody could tell anything about.
-- So do upscaling shaders OpenGL can't run: mpv leaves those out without a
-- word (Anime4K's Restore_CNN_UL reads 16 textures at once, one too many).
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

local fits = {} -- shader file -> does it run on OpenGL as on Vulkan
local function shader_fits(path)
    if fits[path] == nil then
        local f = io.open(mp.command_native({ "expand-path", path }) or path, "r")
        local ok, binds = f ~= nil, 0
        for line in f and f:lines() or function() end do
            local what = line:match("^//!(%u+)")
            if what == "HOOK" or what == "DESC" then
                binds = 0
            elseif what == "BIND" then
                binds = binds + 1
                ok = ok and binds < 16
            elseif what == "COMPUTE" or what == "BUFFER" or what == "TEXTURE" then
                ok = false -- not tried there
            end
        end
        if f then f:close() end
        fits[path] = ok
    end
    return fits[path]
end

local function shaders_fit(list)
    for _, path in ipairs(list or mp.get_property_native("glsl-shaders") or {}) do
        if not shader_fits(path) then return false end
    end
    return true
end

mp.add_hook("on_preloaded", 50, function()
    if not first then return end -- the window is open by now
    first = false
    if unset("gpu-api") and unset("gpu-context") and plain_video() and shaders_fit() then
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

local function back()
    mp.set_property("gpu-api", before)
    before = nil
end

-- What really gets decoded has the last word (also for a file opened later in
-- the same window), and so do shaders picked while it plays: mpv makes its
-- window again with Vulkan.
mp.observe_property("video-params", "native", function(_, p)
    if before and p and deep(p) then back() end
end)
mp.observe_property("glsl-shaders", "native", function(_, list)
    if before and not shaders_fit(list) then back() end
end)
