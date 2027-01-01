-- "Restyle, keep signs" for styled (ASS) subtitles. Loaded by player.py
-- (local files) and streaming.py (online episodes) with that setting only.
-- mpv's own sub-ass-override=yes leaves ASS styles alone and =force also
-- repaints songs, so the --sub-* look goes onto the dialogue styles by name
-- (sub-ass-style-overrides). A file with nothing but dialogue styles gets
-- =force instead: there libass keeps signs that are placed by hand. Only bold
-- isn't part of =force, so that still goes on by name.

local mp = require("mp")

local OPTION = "sub-ass-style-overrides"
local user_overrides = mp.get_property_native(OPTION) or {} -- from mpv.conf
local applied = nil
local forced = false

-- Style names are free text, but groups keep to the same few words.
local DIALOGUE = { "default", "main", "dialog", "subtitle", "italic", "flashback", "thought", "narrat", "overlap", "internal", "speech" }
local OTHER = { "sign", "song", "title", "karaoke", "romaji", "kanji", "lyric", "caption", "eyecatch", "credit", "logo", "insert", "typeset", "opening", "ending", "preview", "note", "card" }
local OTHER_WORDS = { op = true, ed = true, ts = true, kara = true, rom = true, kan = true, eng = true, jp = true, jpn = true, staff = true, screen = true }

local function has_any(name, list)
    for _, word in ipairs(list) do
        if name:find(word, 1, true) then return true end
    end
    return false
end

local function is_other(name)
    name = name:lower():gsub("subtitle", "") -- no title
    if has_any(name, OTHER) then return true end
    for word in name:gmatch("%a+") do
        if OTHER_WORDS[word] then return true end
    end
    return false
end

local function trim(s) return (s:match("^%s*(.-)%s*$")) end

-- The styles of an ASS header in order, and its PlayResY as libass reads it.
local function parse_header(header)
    local styles, cols, section = {}, nil, ""
    local res_x, res_y
    for raw in header:gmatch("[^\r\n]+") do
        local line = trim(raw)
        local head = line:match("^%[(.+)%]$")
        if head then
            section = head:lower()
        elseif section:find("styles", 1, true) then
            local format, style = line:match("^[Ff]ormat:(.*)"), line:match("^[Ss]tyle:(.*)")
            if format then
                cols = {}
                for col in format:gmatch("[^,]+") do cols[#cols + 1] = trim(col):lower() end
            elseif style and cols then
                local st, n = {}, 0
                for val in (style .. ","):gmatch("([^,]*),") do
                    n = n + 1
                    if cols[n] then st[cols[n]] = trim(val) end
                end
                if st.name and st.name ~= "" then styles[#styles + 1] = st end
            end
        else
            res_x = tonumber(line:match("^[Pp]lay[Rr]es[Xx]:%s*(%d+)")) or res_x
            res_y = tonumber(line:match("^[Pp]lay[Rr]es[Yy]:%s*(%d+)")) or res_y
        end
    end
    if not res_y or res_y <= 0 then
        res_y = res_x and res_x > 0 and (res_x == 1280 and 1024 or res_x * 3 / 4) or 288
    end
    return styles, res_y
end

-- Dialogue styles by name, or, for a name that says nothing, by sharing the
-- main style's font at about its size. Second result: all of them are.
local function dialogue_styles(styles)
    local main
    for _, st in ipairs(styles) do
        if not is_other(st.name) and has_any(st.name:lower(), DIALOGUE) then main = st; break end
    end
    if not main then
        for _, st in ipairs(styles) do
            if not is_other(st.name) then main = st; break end
        end
    end
    local out = {}
    for _, st in ipairs(styles) do
        if main and not is_other(st.name) then
            local size, want = tonumber(st.fontsize) or 0, tonumber(main.fontsize) or 0
            local alike = (st.fontname or ""):lower() == (main.fontname or ""):lower()
                and size >= want * 0.7 and size <= want * 1.3
            if alike or has_any(st.name:lower(), DIALOGUE) then out[#out + 1] = st end
        end
    end
    return out, #out == #styles
end

-- mpv's #AARRGGBB as ASS's &HAABBGGRR, where 00 is solid.
local function ass_color(prop)
    local a, r, g, b = (mp.get_property(prop) or ""):match("^#(%x%x)(%x%x)(%x%x)(%x%x)$")
    if not a then return nil end
    return string.format("&H%02X%s%s%s", 255 - tonumber(a, 16), b, g, r)
end

local BORDER_STYLES = { ["outline-and-shadow"] = 1, ["opaque-box"] = 3, ["background-box"] = 4 }

-- The --sub-* look as ASS style fields (bold first), scaled as mpv does for
-- plain tracks.
local function look(res_y)
    local num = function(prop, default) return mp.get_property_number(prop, default) or default end
    local scale = res_y / 720
    local size = num("sub-font-size", 38) * num("sub-scale", 1) * scale
    return {
        "Bold=" .. (mp.get_property_bool("sub-bold", false) and "1" or "0"),
        "FontName=" .. (mp.get_property("sub-font") or "sans-serif"),
        string.format("FontSize=%.2f", size),
        "PrimaryColour=" .. (ass_color("sub-color") or "&H00FFFFFF"),
        "OutlineColour=" .. (ass_color("sub-outline-color") or "&H00000000"),
        "BackColour=" .. (ass_color("sub-back-color") or "&H00000000"),
        "BorderStyle=" .. (BORDER_STYLES[mp.get_property("sub-border-style")] or 1),
        string.format("Outline=%.2f", num("sub-outline-size", 1.65) * scale),
        string.format("Shadow=%.2f", num("sub-shadow-offset", 0) * scale),
        string.format("Blur=%.2f", num("sub-blur", 0) * scale),
    }
end

local function apply()
    local codec = mp.get_property("current-tracks/sub/codec")
    local header = (codec == "ass" or codec == "ssa") and mp.get_property("sub-ass-extradata") or ""
    local list, all = {}, false
    for _, o in ipairs(user_overrides) do list[#list + 1] = o end
    if header ~= "" then
        local styles, res_y = parse_header(header)
        local dialogue
        dialogue, all = dialogue_styles(styles)
        all = all and #dialogue > 0
        local fields = look(res_y)
        for _, st in ipairs(dialogue) do
            -- mpv splits "Style.Field=value" at the first dot.
            if not st.name:find("[.=]") then
                for i = 1, all and 1 or #fields do list[#list + 1] = st.name .. "." .. fields[i] end
            end
        end
    end
    if all ~= forced then
        forced = all
        mp.set_property("file-local-options/sub-ass-override", all and "force" or "yes")
    end
    local key = table.concat(list, "\n")
    if key ~= (applied or table.concat(user_overrides, "\n")) then
        applied = key
        mp.set_property_native(OPTION, list)
    end
end

-- One pass for a burst of changes (a new file, a new look).
local pending = nil
local function soon()
    if not pending then
        pending = mp.add_timeout(0, function() pending = nil; apply() end)
    end
end

for _, prop in ipairs({
    -- mpv doesn't announce a new sub-ass-extradata on a track switch: sid does.
    "sid", "current-tracks/sub/codec", "sub-ass-extradata", "sub-font", "sub-font-size", "sub-scale", "sub-bold",
    "sub-color", "sub-outline-color", "sub-back-color", "sub-border-style", "sub-outline-size",
    "sub-shadow-offset", "sub-blur",
}) do
    mp.observe_property(prop, "string", soon)
end
-- file-local-options end with their file.
mp.register_event("end-file", function() forced = false end)
