// Anime Hub: the blurred picture behind a menu card (player-menus.lua), like
// the app's cards: backdrop-filter blur(36px) saturate(1.7). Two cards at most:
// a menu (ah_*) and its submenu (bh_*), in pixels from the video's corner. Needs vo=gpu-next.
//!PARAM ah_x
//!TYPE DYNAMIC float
0.0
//!PARAM ah_y
//!TYPE DYNAMIC float
0.0
//!PARAM ah_w
//!TYPE DYNAMIC float
0.0
//!PARAM ah_h
//!TYPE DYNAMIC float
0.0
//!PARAM bh_x
//!TYPE DYNAMIC float
0.0
//!PARAM bh_y
//!TYPE DYNAMIC float
0.0
//!PARAM bh_w
//!TYPE DYNAMIC float
0.0
//!PARAM bh_h
//!TYPE DYNAMIC float
0.0
//!PARAM ah_r
//!TYPE DYNAMIC float
14.0
//!PARAM ah_blur
//!TYPE DYNAMIC float
36.0

//!HOOK OUTPUT
//!BIND HOOKED
//!SAVE AHSMALL
//!WIDTH OUTPUT.w 8 /
//!HEIGHT OUTPUT.h 8 /
//!WHEN ah_w 0 >
//!DESC anime hub glass (shrink)
vec4 hook() {
    vec4 c = vec4(0.0);
    for (int y = 0; y < 4; y++)
        for (int x = 0; x < 4; x++)
            c += HOOKED_texOff(vec2(x, y) * 2.0 - 3.0);
    return c / 16.0;
}

//!HOOK OUTPUT
//!BIND AHSMALL
//!SAVE AHBLUR
//!WIDTH AHSMALL.w
//!HEIGHT AHSMALL.h
//!WHEN ah_w 0 >
//!DESC anime hub glass (across)
vec4 hook() {
    vec4 c = vec4(0.0);
    float t = 0.0, s = ah_blur / 8.0;
    for (int i = -12; i <= 12; i++) {
        float d = float(i) * s * 0.2, w = exp(-d * d / (2.0 * s * s));
        // Past the video are black bars, and they blur in too.
        float at = AHSMALL_pos.x + d * AHSMALL_pt.x;
        if (at > 0.0 && at < 1.0) c += w * AHSMALL_texOff(vec2(d, 0.0));
        t += w;
    }
    return c / t;
}

//!HOOK OUTPUT
//!BIND HOOKED
//!BIND AHBLUR
//!WHEN ah_w 0 >
//!DESC anime hub glass (down, inside the cards)
float card(vec2 at, vec2 size) {
    vec2 h = size * 0.5, q = abs(HOOKED_pos * HOOKED_size - at - h) - h + ah_r;
    return length(max(q, 0.0)) + min(max(q.x, q.y), 0.0) - ah_r;
}

vec4 hook() {
    vec4 o = HOOKED_tex(HOOKED_pos);
    float d = card(vec2(ah_x, ah_y), vec2(ah_w, ah_h));
    if (bh_w > 0.0) d = min(d, card(vec2(bh_x, bh_y), vec2(bh_w, bh_h)));
    if (d > 0.5) return o;
    vec4 c = vec4(0.0);
    float t = 0.0, s = ah_blur / 8.0;
    for (int i = -12; i <= 12; i++) {
        float e = float(i) * s * 0.2, w = exp(-e * e / (2.0 * s * s));
        float at = AHBLUR_pos.y + e * AHBLUR_pt.y;
        if (at > 0.0 && at < 1.0) c += w * AHBLUR_texOff(vec2(0.0, e));
        t += w;
    }
    c /= t;
    float g = dot(c.rgb, vec3(0.213, 0.715, 0.072));
    vec3 b = clamp(g + (c.rgb - g) * 1.7, 0.0, 1.0);
    // The script lays #1c1c21 at 88 % over this. Together that has to look
    // like the app's 80 %, and subtitles (drawn in between) must not shine
    // through, so the difference is taken off here.
    b = clamp((0.2 * b - 0.08 * vec3(0.110, 0.110, 0.129)) / 0.12, 0.0, 1.0);
    return mix(o, vec4(b, o.a), clamp(0.5 - d, 0.0, 1.0));
}
