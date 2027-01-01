-- Easy-read subtitles for Anime Hub: modular readability overlay for mpv.
-- Loaded by player.py (local files) and streaming.py (online episodes).
-- Dormant when off; when enabled on text subtitle tracks, applies any enabled
-- combination of readability font (Lexend / Atkinson Hyperlegible), letter
-- spacing (\fsp), calm low-glare contrast (warm white + translucent box),
-- word-start anchors (bigger first letter / bold word starts / both), and
-- softer word tails — while leaving positioned ASS signs, vector drawings,
-- and bitmap tracks (PGS/VobSub) intact.

local mp = require("mp")
local options = require("mp.options")
local utils = require("mp.utils")

local VALID_ANCHORS = { off = true, bigger = true, bold = true, both = true }
local VALID_FONTS = { keep = true, lexend = true, atkinson = true }
local VALID_TRACKING = { off = true, subtle = true, wide = true }
local FONT_NAMES = { lexend = "Lexend", atkinson = "Atkinson Hyperlegible" }
local TRACKING_PX = { off = 0, subtle = 1.4, wide = 2.8 }
local BITMAP_CODECS = {
    hdmv_pgs_subtitle = true,
    dvd_subtitle = true,
    dvb_subtitle = true,
    xsub = true,
}

local opts = {
    on = false,
    anchors = "bigger",
    dim = true,
    font = "lexend",
    tracking = "subtle",
    contrast = true,
}
options.read_options(opts, "animehub_easyread")

local cfg = {
    on = opts.on == true,
    anchors = VALID_ANCHORS[opts.anchors] and opts.anchors or "bigger",
    dim = opts.dim ~= false,
    font = VALID_FONTS[opts.font] and opts.font or "lexend",
    tracking = VALID_TRACKING[opts.tracking] and opts.tracking or "subtle",
    contrast = opts.contrast ~= false,
}

local cfg_locked = false -- true once changed live via script-message
local user_visible = true
local native_hidden = false
local native_cue = false -- this cue animates, so libass shows it itself
local pending_vis = {} -- FIFO of { val = bool, ts = mp.get_time() } for script-initiated sub-visibility changes
local VIS_EXPECT_TTL = 0.5
local ov = nil
local last_ov_data, last_ov_res_x, last_ov_res_y = nil, nil, nil

-- Parsed ASS header state (from sub-ass-extradata).
local ass_res_x, ass_res_y = 1280, 720
local ass_styles = {}
local last_extradata = nil

-- Decode one UTF-8 codepoint starting at byte index i.
local function utf8_next(s, i)
    local b1 = s:byte(i)
    if not b1 then return nil, i end
    if b1 < 0x80 then return b1, i + 1 end
    if b1 >= 0xC2 and b1 <= 0xDF then
        local b2 = s:byte(i + 1)
        if b2 and b2 >= 0x80 and b2 <= 0xBF then
            return (b1 - 0xC0) * 64 + (b2 - 0x80), i + 2
        end
    elseif b1 >= 0xE0 and b1 <= 0xEF then
        local b2, b3 = s:byte(i + 1), s:byte(i + 2)
        if b2 and b3 and b2 >= 0x80 and b2 <= 0xBF and b3 >= 0x80 and b3 <= 0xBF then
            return (b1 - 0xE0) * 4096 + (b2 - 0x80) * 64 + (b3 - 0x80), i + 3
        end
    elseif b1 >= 0xF0 and b1 <= 0xF4 then
        local b2, b3, b4 = s:byte(i + 1), s:byte(i + 2), s:byte(i + 3)
        if b2 and b3 and b4 and b2 >= 0x80 and b2 <= 0xBF and b3 >= 0x80 and b3 <= 0xBF and b4 >= 0x80 and b4 <= 0xBF then
            return (b1 - 0xF0) * 262144 + (b2 - 0x80) * 4096 + (b3 - 0x80) * 64 + (b4 - 0x80), i + 4
        end
    end
    return b1, i + 1
end

-- Alphabetic letters (Latin, accented/German, Greek, Cyrillic).
-- Digits, punctuation, symbols, and CJK ideographs return false so they pass through untouched.
local function is_letter(cp)
    if not cp then return false end
    if (cp >= 0x41 and cp <= 0x5A) or (cp >= 0x61 and cp <= 0x7A) then return true end
    if (cp >= 0xC0 and cp <= 0xD6) or (cp >= 0xD8 and cp <= 0xF6) or (cp >= 0xF8 and cp <= 0x24F) then return true end
    if cp >= 0x386 and cp <= 0x3CE then return true end
    if cp >= 0x400 and cp <= 0x4FF then return true end
    return false
end

local function is_apostrophe(cp)
    return cp == 0x27 or cp == 0x2019
end

-- Fixation prefix length (must stay identical to easyReadFixLen in web/app.js).
local function fixation_len(n)
    if n <= 2 then return 1 end
    if n <= 4 then return 2 end
    if n <= 7 then return 3 end
    return math.ceil(n * 0.4)
end

-- Softer word tails: a darker shade of the same colour (must match .er-tail in
-- web/style.css). Never transparency, which lets the picture shine through.
local TAIL_SHADE = 0.86
local function tail_color(col)
    local hex = ("000000" .. ((col or ""):match("&?[Hh](%x+)") or "FFFFFF")):sub(-6)
    return "&H" .. hex:gsub("%x%x", function(ch)
        return string.format("%02X", math.floor(tonumber(ch, 16) * TAIL_SHADE + 0.5))
    end) .. "&"
end

-- Transform plain subtitle text (no ASS braces or \N escapes) according to anchors + dim.
local function transform_plain(text, anchors, use_dim, cur_fs, color)
    if text == "" or anchors == "off" then return text end
    local out = {}
    local len = #text
    local i = 1
    local big_fs = math.max(1, math.floor(cur_fs * 1.26 + 0.5))
    local hi = use_dim and ("\\1c" .. color) or ""
    local lo = use_dim and ("\\1c" .. tail_color(color)) or ""

    while i <= len do
        local cp, nxt = utf8_next(text, i)
        if is_letter(cp) then
            -- Collect one word: letters plus internal apostrophes (e.g. We'll, don't).
            local chars = { text:sub(i, nxt - 1) }
            local letter_count = 1
            local pre_apos = nil
            local j = nxt
            while j <= len do
                local c2, n2 = utf8_next(text, j)
                if is_letter(c2) then
                    chars[#chars + 1] = text:sub(j, n2 - 1)
                    letter_count = letter_count + 1
                    j = n2
                elseif is_apostrophe(c2) then
                    local c3 = utf8_next(text, n2)
                    if is_letter(c3) then
                        if not pre_apos then pre_apos = #chars end
                        chars[#chars + 1] = text:sub(j, n2 - 1)
                        j = n2
                    else
                        break
                    end
                else
                    break
                end
            end

            local word = table.concat(chars)
            if anchors == "bigger" then
                if letter_count >= 2 then
                    out[#out + 1] = string.format("{%s\\fs%d}%s{\\fs%d%s}%s",
                        hi, big_fs, chars[1], cur_fs, lo, table.concat(chars, "", 2))
                else
                    out[#out + 1] = use_dim and ("{" .. hi .. "}" .. word .. "{" .. lo .. "}") or word
                end
            elseif anchors == "bold" then
                local k = fixation_len(letter_count)
                if pre_apos and k > pre_apos then k = pre_apos end
                if k < 1 then k = 1 end
                local head = table.concat(chars, "", 1, k)
                local tail = k < #chars and table.concat(chars, "", k + 1) or ""
                out[#out + 1] = "{" .. hi .. "\\b1}" .. head .. "{\\b0" .. lo .. "}" .. tail
            elseif anchors == "both" then
                local k = fixation_len(letter_count)
                if pre_apos and k > pre_apos then k = pre_apos end
                if k < 1 then k = 1 end
                if letter_count >= 2 then
                    if k == 1 then
                        out[#out + 1] = string.format("{%s\\b1\\fs%d}%s{\\fs%d\\b0%s}%s",
                            hi, big_fs, chars[1], cur_fs, lo, table.concat(chars, "", 2))
                    else
                        local mid = table.concat(chars, "", 2, k)
                        local tail = k < #chars and table.concat(chars, "", k + 1) or ""
                        out[#out + 1] = string.format("{%s\\b1\\fs%d}%s{\\fs%d}%s{\\b0%s}%s",
                            hi, big_fs, chars[1], cur_fs, mid, lo, tail)
                    end
                else
                    out[#out + 1] = "{" .. hi .. "\\b1}" .. word .. "{\\b0" .. lo .. "}"
                end
            else
                out[#out + 1] = word
            end
            i = j
        else
            out[#out + 1] = text:sub(i, nxt - 1)
            i = nxt
        end
    end
    return table.concat(out)
end

-- A tag without a value ({\c} after a coloured name) goes back to the line's
-- style, but the overlay only has mpv's OSD style: write the value out.
-- style_of(name) gives (tags, font size, text colour); name is nil for the line itself.
local function fill_bare_tags(text, style_of)
    local tags, _, color = style_of(nil)
    return (text:gsub("{[^}]*}", function(block)
        return (block:gsub("\\([^\\}]*)", function(tag)
            local name = tag:match("^r%s*(.-)%s*$")
            if name then
                tags, _, color = style_of(name ~= "" and name or nil)
            elseif tag == "c" or tag == "1c" then
                return "\\1c" .. color
            elseif tag == "fs" or tag == "fn" or tag == "3c" then
                return "\\" .. tag .. (tags:match("\\" .. tag .. "([^\\]*)") or "")
            end
        end))
    end))
end

-- Transform an ASS event text while preserving {...} override blocks and \N/\n/\h escapes.
-- style_of: see fill_bare_tags, which has to run first.
local function transform_ass_text(text, anchors, use_dim, style_of)
    if anchors == "off" then return text end
    local out = {}
    local _, cur_fs, cur_color = style_of(nil)
    local len = #text
    local i = 1
    local plain_start = 1

    local function flush(stop_before)
        if stop_before >= plain_start then
            out[#out + 1] = transform_plain(text:sub(plain_start, stop_before), anchors, use_dim, cur_fs, cur_color)
        end
    end

    local function scan_block(block)
        local p = 2 -- skip opening '{'
        local blen = #block - 1 -- skip closing '}'
        local paren = 0
        while p <= blen do
            local c = block:sub(p, p)
            if c == "(" then
                paren = paren + 1
            elseif c == ")" then
                if paren > 0 then paren = paren - 1 end
            elseif c == "\\" and paren == 0 then
                local tag = block:sub(p + 1, blen):match("^[^\\]*")
                local fs_num = tag:match("^fs(%d+%.?%d*)")
                local reset = tag:match("^r%s*(.-)%s*$")
                if fs_num then
                    local num = tonumber(fs_num)
                    if num and num > 0 then cur_fs = math.floor(num + 0.5) end
                elseif reset then
                    _, cur_fs, cur_color = style_of(reset ~= "" and reset or nil)
                else
                    local hex = tag:match("^1?c&?[Hh](%x+)")
                    if hex then cur_color = "&H" .. hex .. "&" end
                end
            end
            p = p + 1
        end
    end

    while i <= len do
        local ch = text:sub(i, i)
        if ch == "{" then
            local close = text:find("}", i + 1, true)
            if close then
                flush(i - 1)
                local block = text:sub(i, close)
                local before = cur_color
                scan_block(block)
                -- Digits and punctuation count as tail too, until a word starts.
                if use_dim and cur_color ~= before then
                    block = block:sub(1, -2) .. "\\1c" .. tail_color(cur_color) .. "}"
                end
                out[#out + 1] = block
                i = close + 1
                plain_start = i
            else
                i = i + 1
            end
        elseif ch == "\\" and i < len then
            local nxt = text:sub(i + 1, i + 1)
            if nxt == "N" or nxt == "n" or nxt == "h" then
                flush(i - 1)
                out[#out + 1] = text:sub(i, i + 1)
                i = i + 2
                plain_start = i
            else
                i = i + 1
            end
        else
            i = i + 1
        end
    end
    flush(len)
    return table.concat(out)
end

local function strip_ass_tags(text)
    return (text:gsub("{[^}]*}", ""))
end

-- Convert mpv #AARRGGBB color string to ASS color (&HBBGGRR&) and inverted alpha (&HAA&).
local function mpv_color_to_ass(col, def_rgb, def_a)
    if type(col) == "string" then
        local a, r, g, b = col:match("^#(%x%x)(%x%x)(%x%x)(%x%x)$")
        if a then
            local alpha = 255 - tonumber(a, 16)
            return string.format("&H%s%s%s&", b:upper(), g:upper(), r:upper()),
                   string.format("&H%02X&", alpha)
        end
        local r2, g2, b2 = col:match("^#(%x%x)(%x%x)(%x%x)$")
        if r2 then
            return string.format("&H%s%s%s&", b2:upper(), g2:upper(), r2:upper()), "&H00&"
        end
    end
    return def_rgb or "&HFFFFFF&", def_a or "&H00&"
end

-- Convert ASS style &HAABBGGRR color to (\c, \a).
local function ass_style_color(col)
    if type(col) ~= "string" then return "&HFFFFFF&", "&H00&" end
    local h = col:match("^&[Hh](%x+)")
    if not h then return "&HFFFFFF&", "&H00&" end
    while #h < 8 do h = "0" .. h end
    local a = h:sub(1, 2):upper()
    local bgr = h:sub(3, 8):upper()
    return "&H" .. bgr .. "&", "&H" .. a .. "&"
end

-- Parse [Script Info] PlayRes and [V4+ Styles] from sub-ass-extradata.
local function parse_extradata(extra)
    if extra == last_extradata then return end
    last_extradata = extra
    ass_res_x, ass_res_y = 1280, 720
    ass_styles = {}
    if type(extra) ~= "string" or extra == "" then return end

    local format_cols = nil
    local in_styles = false
    for raw in extra:gmatch("[^\r\n]+") do
        local line = raw:match("^%s*(.-)%s*$")
        local sec = line:match("^%[(.+)%]$")
        if sec then
            in_styles = (sec:lower() == "v4+ styles" or sec:lower() == "v4 styles")
        elseif not in_styles then
            local rx = line:match("^[Pp]lay[Rr]es[Xx]:%s*(%d+)")
            local ry = line:match("^[Pp]lay[Rr]es[Yy]:%s*(%d+)")
            if rx and tonumber(rx) > 0 then ass_res_x = tonumber(rx) end
            if ry and tonumber(ry) > 0 then ass_res_y = tonumber(ry) end
        else
            local fmt = line:match("^[Ff]ormat:%s*(.+)$")
            if fmt then
                format_cols = {}
                for col in fmt:gmatch("[^,]+") do
                    format_cols[#format_cols + 1] = col:match("^%s*(.-)%s*$"):lower()
                end
            else
                local body = line:match("^[Ss]tyle:%s*(.+)$")
                if body and format_cols then
                    local vals = {}
                    local pos = 1
                    for idx = 1, #format_cols do
                        if idx == #format_cols then
                            vals[format_cols[idx]] = body:sub(pos):match("^%s*(.-)%s*$")
                        else
                            local comma = body:find(",", pos, true)
                            if not comma then break end
                            vals[format_cols[idx]] = body:sub(pos, comma - 1):match("^%s*(.-)%s*$")
                            pos = comma + 1
                        end
                    end
                    if vals.name and vals.name ~= "" then
                        ass_styles[vals.name] = vals
                    end
                end
            end
        end
    end
end

-- Build ASS tag prefix from a parsed [V4+ Styles] entry (optionally applying Easy-read overrides).
local function style_to_tags(st, scale, force_regular, apply_er, res_y)
    local fn = (apply_er and FONT_NAMES[cfg.font]) or st.fontname or "sans-serif"
    local fs = math.max(8, math.floor((tonumber(st.fontsize) or 40) * scale + 0.5))
    local c1, a1 = ass_style_color(st.primarycolour)
    local c3, a3 = ass_style_color(st.outlinecolour)
    local c4, a4 = ass_style_color(st.backcolour)
    local bold = (not force_regular and tonumber(st.bold) and tonumber(st.bold) ~= 0) and 1 or 0
    local ital = (tonumber(st.italic) and tonumber(st.italic) ~= 0) and 1 or 0
    local bord = (tonumber(st.outline) or 2) * scale
    local shad = (tonumber(st.shadow) or 0) * scale
    local align = tonumber(st.alignment) or 2
    local ratio = res_y / 720.0
    local fsp = apply_er and ((TRACKING_PX[cfg.tracking] or 0) * ratio) or 0
    if apply_er and cfg.contrast then
        c1, a1 = "&HD6F5FF&", "&H00&"
        c3, a3 = "&H000000&", "&H20&"
        bord = 1.0 * ratio
        shad = 0
    end
    local line_c1 = (apply_er and cfg.dim and cfg.anchors ~= "off") and tail_color(c1) or c1
    -- Dialogue lines (apply_er=true) get their outer \an\pos wrapper in render(),
    -- so omit \an here to avoid conflicting alignment tags; signs keep style \an.
    local an_tag = apply_er and "" or string.format("\\an%d", align)
    local tags = string.format(
        "\\fn%s\\fs%d\\fsp%.2f\\b%d\\i%d\\c%s\\1a%s\\3c%s\\3a%s\\4c%s\\4a%s\\bord%.2f\\shad%.2f%s",
        fn, fs, fsp, bold, ital, line_c1, a1, c3, a3, c4, a4, bord, shad, an_tag
    )
    return tags, fs, c1, align
end

-- Build ASS tag prefix from mpv's active sub-* properties plus Easy-read overrides.
local function mpv_style_tags(res_y, force_regular)
    local sub_scale = mp.get_property_number("sub-scale", 1.0) or 1.0
    local ratio = (res_y / 720.0) * sub_scale
    local fn = FONT_NAMES[cfg.font] or mp.get_property("sub-font") or "sans-serif"
    local raw_fs = mp.get_property_number("sub-font-size", 38) or 38
    local fs = math.max(10, math.floor(raw_fs * ratio + 0.5))
    local bold = (not force_regular and mp.get_property_bool("sub-bold", false)) and 1 or 0
    local c1, a1 = mpv_color_to_ass(mp.get_property("sub-color"), "&HFFFFFF&", "&H00&")
    local c3, a3 = mpv_color_to_ass(mp.get_property("sub-outline-color"), "&H000000&", "&H00&")
    local c4, a4 = mpv_color_to_ass(mp.get_property("sub-back-color"), "&H000000&", "&H80&")
    local bord = (mp.get_property_number("sub-outline-size", 1.65) or 1.65) * ratio
    local shad = (mp.get_property_number("sub-shadow-offset", 0) or 0) * ratio
    local blur = (mp.get_property_number("sub-blur", 0) or 0) * ratio
    local bstyle = mp.get_property("sub-border-style") or "outline-and-shadow"
    local fsp = (TRACKING_PX[cfg.tracking] or 0) * ratio
    if cfg.contrast then
        c1, a1 = "&HD6F5FF&", "&H00&"
        c3, a3 = "&H000000&", "&H20&"
        c4, a4 = "&H100C0A&", "&H64&"
        bord = 1.0 * ratio
        shad = 0
        blur = 0
        bstyle = "background-box"
    elseif bstyle == "background-box" then
        shad = 0
    end
    local line_c1 = (cfg.dim and cfg.anchors ~= "off") and tail_color(c1) or c1
    local tags = string.format(
        "\\fn%s\\fs%d\\fsp%.2f\\b%d\\i0\\c%s\\1a%s\\3c%s\\3a%s\\4c%s\\4a%s\\bord%.2f\\shad%.2f\\blur%.2f",
        fn, fs, fsp, bold, line_c1, a1, c3, a3, c4, a4, bord, shad, blur
    )
    return tags, fs, bstyle, c4, a4, c1, fsp
end

-- Detect signs, typesetting, and vector drawings that should NOT receive word transforms.
local function is_typeset_event(text)
    if text:find("\\p[1-9]") then return true end
    if text:find("\\pos%(") or text:find("\\move%(") or text:find("\\org%(") then return true end
    if text:find("\\frz") or text:find("\\fax") or text:find("\\fay") then return true end
    if text:find("\\i?clip%(") then return true end
    return false
end

-- Parse a Dialogue: line from sub-text/ass-full into (style_name, text).
local function parse_dialogue_line(line)
    local body = line:match("^Dialogue:%s*(.+)$")
    if not body then return nil, line end
    local pos = 1
    local style_name = "Default"
    for field = 1, 9 do
        local comma = body:find(",", pos, true)
        if not comma then return nil, line end
        if field == 4 then
            style_name = body:sub(pos, comma - 1):match("^%s*(.-)%s*$")
        end
        pos = comma + 1
    end
    return style_name, body:sub(pos)
end

-- Fades, moves, \t and karaoke run on libass's clock. The overlay is one
-- still picture (mpv draws its events at time 0), so a cue using them would
-- stand frozen or, with \fad, stay invisible: such cues are left to libass.
local function has_animation(ass)
    for block in ass:gmatch("{[^}]*}") do
        if block:find("\\fade?%(") or block:find("\\move%(") or block:find("\\t%(")
            or block:find("\\[kK][fot]?%d") then
            return true
        end
    end
    return false
end

-- \r returns to a style, but the overlay only has mpv's OSD style: put the
-- tags of the style it means right after each reset.
local function restyle_resets(text, tags_for)
    if not text:find("\\r", 1, true) then return text end
    return (text:gsub("{[^}]*}", function(block)
        return (block:gsub("\\r([^\\}]*)", function(name)
            return "\\r" .. name .. tags_for(name:match("^%s*(.-)%s*$"))
        end))
    end))
end

-- What the tags in s leave switched on, written into state, in order.
local CARRIED = { "fn", "fs", "b", "1c", "1a", "alpha", "i", "u", "s" }
local function tag_state(s, state)
    for seg in s:gmatch("\\([^\\}]*)") do
        if seg:match("^r") then
            state.i, state.u, state.s, state["1a"], state.alpha = "0", "0", "0", nil, nil
        end
        local color = seg:match("^1?c(&.*)")
        if color then state["1c"] = color end
        for name, val in pairs({
            fn = seg:match("^fn(.+)"), fs = seg:match("^fs(%d.*)"), b = seg:match("^b(%d+)$"),
            ["1a"] = seg:match("^1a(&.*)"), alpha = seg:match("^alpha(&.*)"),
            i = seg:match("^i([01])"), u = seg:match("^u([01])"), s = seg:match("^s([01])"),
        }) do
            state[name] = val
        end
    end
    return state
end

-- Split a transformed ASS line on \N/\n into separate visual lines, carrying
-- open formatting (colour, size, bold, italics, ...) across breaks so explicit
-- line spacing never loses it on line 2+.
local function split_visual_lines(line_tags, transformed)
    local out = {}
    local base = tag_state(line_tags, { u = "0", s = "0" })
    local state = tag_state(line_tags, { u = "0", s = "0" })
    local carry = ""
    local cur = {}
    local len = #transformed
    local i = 1
    local function flush_line()
        out[#out + 1] = "{" .. line_tags .. carry .. "}" .. table.concat(cur)
        cur = {}
        carry = ""
        for _, name in ipairs(CARRIED) do
            if state[name] and state[name] ~= base[name] then carry = carry .. "\\" .. name .. state[name] end
        end
    end
    while i <= len do
        local ch = transformed:sub(i, i)
        if ch == "{" then
            local close = transformed:find("}", i + 1, true)
            if close then
                local block = transformed:sub(i, close)
                tag_state(block, state)
                cur[#cur + 1] = block
                i = close + 1
            else
                cur[#cur + 1] = ch
                i = i + 1
            end
        elseif ch == "\\" and i < len and (transformed:sub(i + 1, i + 1) == "N" or transformed:sub(i + 1, i + 1) == "n") then
            flush_line()
            i = i + 2
        else
            cur[#cur + 1] = ch
            i = i + 1
        end
    end
    flush_line()
    return out
end

-- Rounded rectangle ASS vector drawing for background-box / calm-contrast backdrop.
local function box_drawing(cx, y, align, plain_lines, fs, fsp, line_step, res_x, bg_c, bg_a, text_x0, text_x1)
    local max_chars = 0
    for _, ln in ipairs(plain_lines) do
        local n = 0
        local i, l = 1, #ln
        while i <= l do
            local _, nxt = utf8_next(ln, i)
            n = n + 1
            i = nxt
        end
        if n > max_chars then max_chars = n end
    end
    if max_chars == 0 then return nil end
    local pad_x = math.floor(fs * 0.65)
    local pad_y = math.floor(fs * 0.30)
    local char_w = fs * 0.49 + (fsp or 0)
    local est_w = math.min(math.floor(res_x * 0.92), math.floor(max_chars * char_w + pad_x * 2))
    local est_h = math.floor(math.max(0, #plain_lines - 1) * line_step + fs * 1.18 + pad_y * 1.8)
    local r = math.min(math.floor(fs * 0.28), math.floor(est_h / 2))
    local x1 = math.floor(cx - est_w / 2)
    local x2 = x1 + est_w
    if text_x0 and text_x1 then
        -- What libass really drew; the guess above is only the fallback.
        x1 = math.max(0, math.floor(text_x0 - pad_x))
        x2 = math.min(res_x, math.ceil(text_x1 + pad_x))
    end
    local y1, y2
    if align == 8 then
        y1 = math.floor(y - pad_y * 0.6)
        y2 = y1 + est_h
    else
        y2 = math.floor(y + pad_y * 0.7)
        y1 = y2 - est_h
    end
    local d = string.format(
        "m %d %d l %d %d b %d %d %d %d %d %d l %d %d b %d %d %d %d %d %d l %d %d b %d %d %d %d %d %d l %d %d b %d %d %d %d %d %d",
        x1 + r, y1,
        x2 - r, y1, x2, y1, x2, y1, x2, y1 + r,
        x2, y2 - r, x2, y2, x2, y2, x2 - r, y2,
        x1 + r, y2, x1, y2, x1, y2, x1, y2 - r,
        x1, y1 + r, x1, y1, x1, y1, x1 + r, y1
    )
    return string.format("{\\an7\\pos(0,0)\\bord0\\shad0\\blur0\\c%s\\1a%s\\p1}%s{\\p0}", bg_c, bg_a, d)
end

local function is_bitmap_track()
    local codec = mp.get_property("current-tracks/sub/codec")
    return codec ~= nil and BITMAP_CODECS[codec] == true
end

local function has_sub_track()
    local sid = mp.get_property_number("sid")
    return sid ~= nil and sid > 0
end

local function should_take_over()
    return cfg.on and has_sub_track() and not is_bitmap_track()
end

local function set_native_vis(val)
    if mp.get_property_bool("sub-visibility", true) == val then return end
    pending_vis[#pending_vis + 1] = { val = val, ts = mp.get_time() }
    mp.set_property_bool("sub-visibility", val)
end

local function clear_overlay()
    last_ov_data, last_ov_res_x, last_ov_res_y = nil, nil, nil
    if ov then
        ov:remove()
    end
end

-- Horizontal extent libass gives these events (nil when mpv can't say),
-- measured on a hidden overlay as skip-credits.lua does.
local ruler = nil
local function measure_x(events, res_x, res_y)
    if not ruler then
        ruler = mp.create_osd_overlay("ass-events")
        ruler.compute_bounds, ruler.hidden = true, true
    end
    ruler.res_x, ruler.res_y, ruler.data = res_x, res_y, table.concat(events, "\n")
    local b = ruler:update()
    if type(b) == "table" and b.x0 and b.x1 and b.x1 > b.x0 then return b.x0, b.x1 end
    return nil, nil
end

local function render()
    local active = should_take_over()
    if not active then
        clear_overlay()
        native_cue = false
        if native_hidden then
            native_hidden = false
            set_native_vis(user_visible)
        end
        return
    end

    local raw_full = mp.get_property("sub-text/ass-full")
    local override = mp.get_property("sub-ass-override") or "yes"
    -- strip drops the tags natively too, so nothing animates there.
    local animated = override ~= "strip" and raw_full ~= nil and has_animation(raw_full)
    if not native_hidden then
        user_visible = mp.get_property_bool("sub-visibility", true)
        native_hidden = true
    end
    native_cue = animated
    set_native_vis(animated and user_visible)

    if animated or not user_visible then
        clear_overlay()
        return
    end

    if not raw_full or raw_full == "" then
        -- While sub-ass is enabled, wait for sub-text/ass-full rather than
        -- flashing stripped plain text (which drops signs and italics) for a frame.
        if mp.get_property_bool("sub-ass", true) and mp.get_property("current-tracks/sub/codec") ~= nil then
            clear_overlay()
            return
        end
        local plain = mp.get_property("sub-text")
        if not plain or plain == "" then
            clear_overlay()
            return
        end
        raw_full = plain:gsub("\r?\n", "\\N")
    end

    local extra = mp.get_property("sub-ass-extradata")
    parse_extradata(extra)
    local res_x, res_y = ass_res_x, ass_res_y
    local keep_ass = (override == "no" or override == "scale") and next(ass_styles) ~= nil
    local strip_ass = (override == "strip")
    local force_regular = (cfg.anchors == "bold" or cfg.anchors == "both")
    local use_dim = (cfg.dim and cfg.anchors ~= "off")

    local base_tags, base_fs, bstyle, bg_c, bg_a, base_color, base_fsp = mpv_style_tags(res_y, force_regular)
    local sub_scale = mp.get_property_number("sub-scale", 1.0) or 1.0
    local style_scale = override == "scale" and sub_scale or 1.0
    local ratio = (res_y / 720.0) * sub_scale
    local line_gap = (mp.get_property_number("sub-line-spacing", 0) or 0) * ratio
    local line_step = math.max(math.floor(base_fs * 0.85), math.floor(base_fs * 1.18 + line_gap + 0.5))
    -- While the controls show, lines at the top sit below the title; sub-pos
    -- then leaves the bottom ones' share of that to the margin (player-*.lua).
    local drop = mp.get_property_number("user-data/anime-hub/sub-drop", 0) or 0
    local sub_pos = (mp.get_property_number("sub-pos", 100) or 100) - drop
    local cx = math.floor(res_x / 2)
    local margin_v = math.floor(res_y * 0.045)
    local bot_y = math.floor(margin_v + (res_y - 2 * margin_v) * (math.max(0, math.min(100, sub_pos)) / 100))
    local top_y = margin_v + math.floor(res_y * drop / 100)

    -- Tags, font size, text colour and placement a dialogue line starts with,
    -- and returns to after \r.
    local function dialogue_style(st)
        if keep_ass and st then
            return style_to_tags(st, style_scale, force_regular, true, res_y)
        end
        local tags, align = base_tags, 2
        if st then
            -- mpv's look replaces the style's font and colours, but libass
            -- still keeps its italics, underline, strike-out and placement.
            if (tonumber(st.italic) or 0) ~= 0 then tags = tags .. "\\i1" end
            if (tonumber(st.underline) or 0) ~= 0 then tags = tags .. "\\u1" end
            if (tonumber(st.strikeout) or 0) ~= 0 then tags = tags .. "\\s1" end
            align = tonumber(st.alignment) or 2
        end
        return tags, base_fs, base_color, align
    end

    local bottom_lines, bottom_plain = {}, {}
    local top_lines, top_plain = {}, {}
    local sign_events = {}

    for line in raw_full:gmatch("[^\r\n]+") do
        if line ~= "" then
            local style_name, text = parse_dialogue_line(line)
            if strip_ass then
                if not text:find("\\p[1-9]") then
                    local clean = strip_ass_tags(text)
                    if clean ~= "" then
                        local t = transform_ass_text(clean, cfg.anchors, use_dim, function() return base_tags, base_fs, base_color end)
                        for _, vl in ipairs(split_visual_lines(base_tags, t)) do
                            bottom_lines[#bottom_lines + 1] = vl
                        end
                        for seg in (clean:gsub("\\[Nn]", "\n")):gmatch("[^\n]+") do
                            bottom_plain[#bottom_plain + 1] = seg
                        end
                    end
                end
            elseif is_typeset_event(text) then
                -- Preserve positioned signs and vector drawings untouched.
                local function sign_style(name)
                    local st = ass_styles[name or style_name or ""] or ass_styles[style_name or ""]
                    if st then return style_to_tags(st, style_scale, false, false, res_y) end
                    return base_tags, base_fs, base_color
                end
                sign_events[#sign_events + 1] = "{" .. (sign_style()) .. "}"
                    .. restyle_resets(fill_bare_tags(text, sign_style), function(name) return (sign_style(name)) end)
            else
                local function line_style(name)
                    return dialogue_style(ass_styles[name or style_name or ""] or ass_styles[style_name or ""])
                end
                local line_tags, _, _, align = line_style()
                local inline_an = text:match("\\an([1-9])")
                if inline_an then align = tonumber(inline_an) end
                local transformed = transform_ass_text(fill_bare_tags(text, line_style), cfg.anchors, use_dim, line_style)
                transformed = restyle_resets(transformed, function(name) return (line_style(name)) end)
                local plain = strip_ass_tags(text)
                if align >= 7 and align <= 9 then
                    for _, vl in ipairs(split_visual_lines(line_tags, transformed)) do
                        top_lines[#top_lines + 1] = vl
                    end
                    for seg in (plain:gsub("\\[Nn]", "\n")):gmatch("[^\n]+") do
                        top_plain[#top_plain + 1] = seg
                    end
                else
                    for _, vl in ipairs(split_visual_lines(line_tags, transformed)) do
                        bottom_lines[#bottom_lines + 1] = vl
                    end
                    for seg in (plain:gsub("\\[Nn]", "\n")):gmatch("[^\n]+") do
                        bottom_plain[#bottom_plain + 1] = seg
                    end
                end
            end
        end
    end

    local draw_box = (bstyle == "background-box") and (cfg.contrast or not keep_ass)
    local box_c = cfg.contrast and "&H100C0A&" or bg_c
    local box_a = cfg.contrast and "&H64&" or bg_a
    local events = {}
    for _, s in ipairs(sign_events) do
        events[#events + 1] = s
    end
    local function add_block(lines, plain, y, align, positioned)
        if draw_box then
            local x0, x1 = measure_x(positioned, res_x, res_y)
            local box = box_drawing(cx, y, align, plain, base_fs, base_fsp, line_step, res_x, box_c, box_a, x0, x1)
            if box then events[#events + 1] = box end
        end
        for _, ev in ipairs(positioned) do
            events[#events + 1] = ev
        end
    end
    if #bottom_lines > 0 then
        local align = sub_pos <= 25 and 8 or 2
        local n = #bottom_lines
        local positioned = {}
        for idx, vl in ipairs(bottom_lines) do
            local ly = align == 8 and (bot_y + (idx - 1) * line_step) or (bot_y - (n - idx) * line_step)
            positioned[#positioned + 1] = string.format("{\\an%d\\pos(%d,%d)}%s", align, cx, ly, vl)
        end
        add_block(bottom_lines, bottom_plain, bot_y, align, positioned)
    end
    if #top_lines > 0 then
        local positioned = {}
        for idx, vl in ipairs(top_lines) do
            local ly = top_y + (idx - 1) * line_step
            positioned[#positioned + 1] = string.format("{\\an8\\pos(%d,%d)}%s", cx, ly, vl)
        end
        add_block(top_lines, top_plain, top_y, 8, positioned)
    end

    if #events == 0 then
        clear_overlay()
        return
    end
    if not ov then
        ov = mp.create_osd_overlay("ass-events")
    end
    local data = table.concat(events, "\n")
    if data == last_ov_data and res_x == last_ov_res_x and res_y == last_ov_res_y then
        return
    end
    last_ov_data, last_ov_res_x, last_ov_res_y = data, res_x, res_y
    ov.res_x = res_x
    ov.res_y = res_y
    ov.z = 0
    ov.data = data
    ov:update()
end

local function apply_cfg(data, from_user)
    if type(data) ~= "table" then return end
    if from_user then cfg_locked = true end
    local changed = false
    if type(data.on) == "boolean" and data.on ~= cfg.on then cfg.on = data.on; changed = true end
    if VALID_ANCHORS[data.anchors] and data.anchors ~= cfg.anchors then cfg.anchors = data.anchors; changed = true end
    if type(data.dim) == "boolean" and data.dim ~= cfg.dim then cfg.dim = data.dim; changed = true end
    if VALID_FONTS[data.font] and data.font ~= cfg.font then cfg.font = data.font; changed = true end
    if VALID_TRACKING[data.tracking] and data.tracking ~= cfg.tracking then cfg.tracking = data.tracking; changed = true end
    if type(data.contrast) == "boolean" and data.contrast ~= cfg.contrast then cfg.contrast = data.contrast; changed = true end
    if changed then render() end
end

mp.register_script_message("anime-hub-easyread", function(raw)
    if type(raw) ~= "string" then return end
    local ok, data = pcall(utils.parse_json, raw)
    if ok and type(data) == "table" then
        apply_cfg(data, true)
    elseif raw == "off" or raw == "on" then
        apply_cfg({ on = raw == "on" }, true)
    end
end)

local toggle_seq = 0
mp.register_script_message("anime-hub-easyread-toggle", function()
    cfg_locked = true
    cfg.on = not cfg.on
    toggle_seq = toggle_seq + 1
    render()
    if mp.get_property_bool("user-data/anime-hub/hud") then
        mp.commandv("script-message", "anime-hub-hud", "msg", "subs", "Easy-read", cfg.on and "On" or "Off")
    else
        mp.osd_message("Easy-read subtitles: " .. (cfg.on and "on" or "off"))
    end
    local msg = utils.format_json({ on = cfg.on, anchors = cfg.anchors, seq = "k" .. toggle_seq })
    mp.commandv("script-message", "anime-hub-easyread", msg)
    mp.set_property_native("user-data/anime-hub/easyread", msg)
end)

mp.register_script_message("anime-hub-info", function(raw)
    if cfg_locked then return end
    local ok, data = pcall(utils.parse_json, raw)
    if ok and type(data) == "table" and type(data.easy_read) == "table" then
        apply_cfg(data.easy_read, false)
    end
end)

-- Intercept external sub-visibility toggles (e.g. pressing 'v' / 'c') while active.
mp.observe_property("sub-visibility", "bool", function(_, val)
    local now = mp.get_time()
    while #pending_vis > 0 and now - pending_vis[1].ts > VIS_EXPECT_TTL do
        table.remove(pending_vis, 1)
    end
    if #pending_vis > 0 then
        for i = 1, #pending_vis do
            if pending_vis[i].val == val then
                for _ = 1, i do table.remove(pending_vis, 1) end
                return
            end
        end
    end
    if not native_hidden then return end
    if native_cue then
        -- libass shows this cue itself, so the property is the user's choice.
        if val == user_visible then return end
        user_visible = val
    elseif val == true then
        user_visible = not user_visible
        set_native_vis(false)
    else
        return
    end
    render()
    if mp.get_property_bool("user-data/anime-hub/hud") then
        mp.commandv("script-message", "anime-hub-hud", "msg", "subs", "Subtitles", user_visible and "On" or "Off")
    else
        mp.osd_message("Subtitles: " .. (user_visible and "yes" or "no"))
    end
end)

local WATCH = {
    "sub-text/ass-full", "sub-ass", "sub-ass-extradata", "sid",
    "current-tracks/sub/codec", "sub-pos", "user-data/anime-hub/sub-drop", "sub-font", "sub-font-size",
    "sub-bold", "sub-color", "sub-outline-size", "sub-outline-color",
    "sub-blur", "sub-border-style", "sub-back-color", "sub-shadow-offset",
    "sub-line-spacing", "sub-scale", "sub-ass-override",
}
for _, prop in ipairs(WATCH) do
    mp.observe_property(prop, "string", render)
end
-- Fall back to sub-text only when sub-ass is disabled or no subtitle codec is
-- reported, avoiding a redundant double render on every normal ASS/SRT/VTT cue.
mp.observe_property("sub-text", "string", function()
    if mp.get_property_bool("sub-ass", true) and mp.get_property("current-tracks/sub/codec") ~= nil then
        return
    end
    render()
end)

mp.register_event("shutdown", function()
    clear_overlay()
    if ruler then ruler:remove() end
end)
