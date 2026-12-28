-- Anime Hub: "Sharper video" (Decision 147). Anime4K's shaders draw a video
-- of up to 1080p bigger with clean lines. The levels are Elias's picks out of
-- 26 combinations: Light cleans the lines once, the others twice, with bigger
-- networks each time. Medium and up also smooth banding, which clean lines
-- make easier to see.
-- "off" leaves mpv with the shaders and the deband it came with, from the
-- user's own mpv.conf; "none" takes those shaders out as well, whatever the
-- video. With a level, HDR (these are made for normal video) and anything
-- above 1080p (four times the work and nothing to gain) keep the user's own.
-- A list they pick with a key while it plays stays until the next change here.
-- A level this graphics card can't draw in time, or has no memory left for,
-- steps down by itself.
local o = { mode = "off" }
require("mp.options").read_options(o, "animehub_sharp")

local DIR = (debug.getinfo(1, "S").source:sub(2):match("^(.*[/\\])") or "") .. "shaders/Anime4K_"
local function list(...)
    local out = { ... }
    for i, name in ipairs(out) do out[i] = DIR .. name .. ".glsl" end
    return out
end
-- work: a frame's milliseconds on a weak graphics chip (Ryzen 7 7700's own, 1080p to 1440p).
-- mb: graphics memory the window then holds, 250 without any (RTX 4070 Ti SUPER, 1080p to 1440p).
local LEVELS = {
    { id = "max", work = 549, mb = 2080, deband = true, shaders = list("Clamp_Highlights", "Restore_CNN_UL", "Upscale_CNN_x2_UL", "AutoDownscalePre_x2", "AutoDownscalePre_x4", "Restore_CNN_UL", "Upscale_CNN_x2_UL") },
    { id = "strong", work = 262, mb = 1570, deband = true, shaders = list("Clamp_Highlights", "Restore_CNN_VL", "Upscale_CNN_x2_VL", "Restore_CNN_M", "AutoDownscalePre_x2", "AutoDownscalePre_x4", "Upscale_CNN_x2_M") },
    { id = "medium", work = 89, mb = 970, deband = true, shaders = list("Clamp_Highlights", "Restore_CNN_M", "Upscale_CNN_x2_M", "AutoDownscalePre_x2", "AutoDownscalePre_x4", "Restore_CNN_M", "Upscale_CNN_x2_M") },
    { id = "light", work = 50, mb = 720, shaders = list("Clamp_Highlights", "Restore_CNN_M", "Upscale_CNN_x2_M", "AutoDownscalePre_x2", "AutoDownscalePre_x4", "Upscale_CNN_x2_S") },
    { id = "least", work = 27, mb = 590, shaders = list("Clamp_Highlights", "Restore_CNN_S", "Upscale_CNN_x2_S", "AutoDownscalePre_x2", "AutoDownscalePre_x4", "Upscale_CNN_x2_S") }, -- only stepped down to
}
local function level(id)
    for i, l in ipairs(LEVELS) do if l.id == id then return i end end
end

local BAND = { deband = true, ["deband-iterations"] = 4, ["deband-threshold"] = 48, ["deband-range"] = 16, ["deband-grain"] = 4 }
local band_was = nil -- the user's own values, while a level's are in
local function band(on)
    if on == (band_was ~= nil) then return end
    local was = {}
    for name, v in pairs(on and BAND or band_was) do
        was[name] = mp.get_property_native(name)
        mp.set_property_native(name, v)
    end
    band_was = on and was or nil
end

-- The list without the menus' glass (player-menus.lua adds and removes it), and the glass.
local function now()
    local rest, glass = {}, {}
    for _, path in ipairs(mp.get_property_native("glsl-shaders") or {}) do
        local to = path:find("player-glass.glsl", 1, true) and glass or rest
        to[#to + 1] = path
    end
    return rest, glass
end

local own, put = now(), nil -- the user's list; what this script set last
local function plain() return o.mode == "none" end
local at = nil -- the level drawn, when this graphics card can't do the picked one; 0 for none
local why = "" -- and what stopped the picked one: "memory" or "slow"

local function why_not()
    local p = mp.get_property_native("video-params") or {}
    if p.gamma == "pq" or p.gamma == "hlg" then return "HDR" end
    if (p.w or 0) > 2048 or (p.h or 0) > 1200 then return "above 1080p" end
end

local function drawn()
    return not why_not() and LEVELS[at or level(o.mode) or 0] or nil
end

local function apply()
    local rest, glass = now()
    if table.concat(rest, "\n") ~= table.concat(put or own, "\n") then own = rest end -- picked by hand meanwhile
    local l = drawn()
    -- Nothing fits (0): no shaders at all, the user's own could be the heaviest.
    local want = l and l.shaders or (plain() or at == 0 and not why_not()) and {} or own
    if table.concat(rest, "\n") ~= table.concat(want, "\n") then
        local all = {}
        for _, part in ipairs({ want, glass }) do
            for _, path in ipairs(part) do all[#all + 1] = path end
        end
        mp.set_property_native("glsl-shaders", all)
    end
    band(l ~= nil and l.deband == true)
    put = want
    mp.set_property_native("user-data/anime-hub/sharp-now", { mode = level(o.mode) and o.mode or plain() and #own > 0 and "none" or "off", no = why_not() or "", own = #own > 0,
        -- What really runs, for the player's menu, and why it isn't the pick.
        drawn = l and (l.id == "least" and "light" or l.id) or #want == 0 and #own > 0 and "none" or "off", why = at and why or "" })
end

-- Out of graphics memory mpv doesn't slow down, it crashes (a game open beside
-- it is enough). So a level goes in only with room left for it. Linux and
-- Windows ask NVIDIA's own tool, Linux also knows AMD's cards; anywhere else
-- nobody knows, and it goes in.
local WINDOW, SPARE, THUMBS = 250, 400, 200 -- THUMBS: thumbfast's second player comes later
local DECODER = 420 -- what decoding on the card takes; the processor does up to 1080p just as well
local held = 0
local own_mb = 0 -- a list of the user's own takes some, too: by its biggest network
for _, path in ipairs(own) do
    local size = path:match("_(%u+)[_%d]*%.glsl$")
    own_mb = math.max(own_mb, size == "UL" and 2080 or size == "VL" and 1570 or size and 720 or 0)
end
local function free_mb(out)
    local free = tonumber((out or ""):match("%d+"))
    for i = 0, free and -1 or 3 do
        local got = {}
        for _, what in ipairs({ "total", "used" }) do
            local f = io.open("/sys/class/drm/card" .. i .. "/device/mem_info_vram_" .. what)
            got[what] = f and tonumber(f:read("a"))
            if f then f:close() end
        end
        -- A chip inside the processor borrows normal memory and shows a small share.
        if got.total and got.used and got.total > 3e9 then return (got.total - got.used) / 1048576 end
    end
    return free
end

local on_card = nil -- the hwdec it had, once the processor decodes instead
local tight, opened = false, false
local function decoder()
    local tall = false
    for _, t in ipairs(mp.get_property_native("track-list") or {}) do
        tall = tall or t.type == "video" and not t.albumart and (t["demux-h"] or 0) > 1200
    end
    if on_card and tall then
        mp.set_property("hwdec", on_card)
        on_card = nil
    elseif opened and tight and not on_card and not tall then
        on_card = mp.get_property("hwdec")
        mp.set_property("hwdec", "no")
    end
end

-- The best level up to the picked one that fits, counting what the window
-- holds now (see trade). The user's own list counts as a level.
local function room(free)
    if not free or plain() or why_not() then return end
    local pick = level(o.mode)
    local want = pick and LEVELS[pick].mb or own_mb
    if want == 0 then return end
    local may = held > 0 and held + free - SPARE or free - SPARE - THUMBS
    local card = mp.get_property(held > 0 and "hwdec-current" or "hwdec") or "no"
    if card ~= "no" and card ~= "" and want > (held > 0 and may or may - DECODER) then
        tight = true
        decoder()
        if held > 0 and on_card then may = may + DECODER end
    end
    if want <= may then return end
    local to = pick or 1
    while LEVELS[to] and LEVELS[to].mb > may do to = to + 1 end
    at, why = LEVELS[to] and to or 0, "memory"
end
local ASK = { name = "subprocess", args = { "nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits" }, capture_stdout = true, capture_stderr = true, playback_only = false }
-- One list for another while it plays: for a moment both are there. Without
-- room for that the window lets go of everything first (it is made again, a
-- short flicker), which is the only way mpv gives graphics memory back.
local function trade(free)
    local l = drawn()
    local mb = l and l.mb or at ~= 0 and not plain() and own_mb or 0
    local same = table.concat((now()), "\n") == table.concat(l and l.shaders or own, "\n")
    local vo = mp.get_property("vo") or ""
    local first = vo:match("^[^,]+") or mp.get_property("current-vo") or ""
    if free and held > 0 and mb > 0 and not same and first:find("^gpu") and mb - WINDOW > free - SPARE then
        local both = first .. (first == "gpu" and ",gpu-next" or ",gpu") -- a changed list opens the window anew
        mp.set_property_native("glsl-shaders", {})
        put = {}
        mp.set_property("vo", vo == both and first or both)
        held = 0
    end
    apply()
    held = math.max(held, WINDOW, mb)
end

apply() -- before the window opens: quick-start.lua looks at the list
mp.command_native_async(ASK, function(_, r) -- the answer is there before the first picture is
    if held > 0 then return end -- a pick was faster
    room(free_mb(r and r.stdout))
    trade()
end)
mp.add_hook("on_preloaded", 40, function() -- before the decoder starts
    opened = true
    decoder()
end)
local was = why_not()
mp.observe_property("video-params", "native", function(_, p)
    if p and why_not() ~= was then
        was = why_not()
        apply()
    end
end)
mp.register_script_message("anime-hub-sharp", function(mode)
    o.mode, at = mode, nil
    local free = (level(mode) or own_mb > 0) and free_mb((mp.command_native(ASK) or {}).stdout) or nil
    room(free)
    trade(free)
end)

-- Too heavy: drawing takes longer than a frame is shown, two looks in a row.
-- Then the best level that should fit, from what this one took; the next looks
-- check that one, too. Nothing steps back up in this window: a pick starts over.
local LOOK, slow = 0.7, 0
mp.add_periodic_timer(LOOK, function()
    local l, ms = drawn(), 0
    if not l or mp.get_property_native("pause") or table.concat((now()), "\n") ~= table.concat(l.shaders, "\n") then slow = 0 return end
    for _, pass in ipairs((mp.get_property_native("vo-passes") or {}).fresh or {}) do ms = ms + (pass.avg or 0) / 1e6 end
    local fps = (mp.get_property_native("container-fps") or 24) * (mp.get_property_native("speed") or 1)
    local room = 900 / math.max(fps, 1)
    slow = ms > room and slow + 1 or 0
    if slow < 2 then return end
    slow = 0
    local to = level(l.id) + 1
    while LEVELS[to] and ms * LEVELS[to].work / l.work > room do to = to + 1 end
    if not LEVELS[to] and l.id ~= "least" then to = #LEVELS end
    at, why = LEVELS[to] and to or 0, "slow"
    trade(free_mb((mp.command_native(ASK) or {}).stdout))
end)
