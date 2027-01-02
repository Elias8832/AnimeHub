"""In-app "What's new" highlights for Stable releases and Unstable builds.

Curated notes live here so the showcase works completely offline on Linux,
Windows, and Android with zero extra network calls. Every entry has a unique
monotonic integer id that never changes when an Unstable bucket ("next") is
promoted into a numbered Stable release:
- Stable users see the new release once after updating.
- Unstable users see only the newly landed entries since their last dismissed
  id, and are not interrupted by builds that add no new entry.
- Fresh installs mark everything up to the current latest id as seen when the
  first-run tour completes, so new users never get a post-update popup.
"""

import json

from . import VERSION, settings, system

# Platform tags: None = all platforms, "pc" = Linux + Windows,
# "windows" = Windows only, "linux" = Linux only, "android" = Android app.
KINDS = ("new", "improved", "fixed")
REPO_URL = "https://github.com/Elias8832/AnimeHub"


def _item(id_, kind, title, text, icon="star", *, where=None, go=None):
    out = {"id": id_, "kind": kind, "title": title, "text": text, "icon": icon}
    if where:
        out["where"] = where
    if go:
        out["go"] = go
    return out


# Ordered newest-first. When cutting a Stable release (see RELEASE-RUNBOOK.md),
# promote the "next" entry's items into a new versioned entry (keeping every
# item's existing id intact) and leave "next" empty until new work lands.
RELEASES = [
    {
        "key": "next",
        "version": None,
        "base": "0.6",
        "date": "",
        "summary": "New features and improvements since v0.6, available now on Unstable.",
        "items": [
            _item(
                25, "new", "Backup and restore",
                "Save watch history, playlists, custom subtitles, fonts, and settings in one file, or schedule weekly backups.",
                "disk", go={"label": "Backup", "tab": "data", "row": "Back up"},
            ),
            _item(
                26, "new", "Automatic downloads",
                "Follow a show to download new episodes automatically as they air, using the same VPN guard as manual downloads.",
                "download", go={"label": "Library", "view": "library"},
            ),
            _item(
                27, "new", "Native notifications",
                "Opt-in desktop and Android pings for airing episodes, finished downloads, and updates, with a per-show switch in each show's menu.",
                "bell", go={"label": "Notifications", "tab": "notify"},
            ),
            _item(
                28, "new", "Graphics and Performance mode",
                "Auto, Quality, Balanced, and Fast graphics presets plus toggles for glass, blur, hover effects, and animations — smooth even on low-end PCs and VMs.",
                "speed", go={"label": "Graphics", "tab": "performance", "row": "Graphics mode"},
            ),
            _item(
                29, "new", "Sharper video in mpv",
                "Built-in Anime4K presets (Light, Medium, Strong, Max) that step down automatically if your graphics card can't keep up.",
                "tv", where="pc", go={"label": "Player", "tab": "player", "row": "Sharper video"},
            ),
            _item(
                30, "new", "Find and repair damaged episodes",
                "Spot unplayable or cut-short files in Library → Needs a look and re-download a clean replacement safely.",
                "checkc", where="pc", go={"label": "Library", "view": "library"},
            ),
            _item(
                31, "new", "Library Storage and right-click menu",
                "Check disk usage per show, bulk-delete watched files, and play, score, or update shows straight from the Library menu.",
                "layers", where="pc", go={"label": "Library", "view": "library"},
            ),
            _item(
                32, "new", "Discord status",
                "Opt-in Rich Presence that shows friends the anime, episode, cover, and time left while mpv plays.",
                "user", where="pc", go={"label": "Account", "tab": "anilist", "row": "Discord"},
            ),
            _item(
                33, "new", "Download episodes to your phone",
                "Download episodes straight onto your Android phone through Termux for offline watching.",
                "phone", where="android", go={"label": "Online", "tab": "online"},
            ),
            _item(
                34, "improved", "Faster episode starts",
                "Hovering an episode prepares the stream ahead, recently closed episodes stay warm for 5 minutes, and OpenGL cuts Vulkan startup lag on NVIDIA.",
                "play", where="pc",
            ),
            _item(
                35, "improved", "Compact Settings and full PC polish",
                "One-line Settings rows with jump links, redesigned show pages and search, faster Library scrolling, and a compact horizontal Journal History strip.",
                "sliders", go={"label": "Settings", "tab": "appearance"},
            ),
            _item(
                36, "improved", "Smarter search",
                "Global search now finds episodes by number, playlists, voice actors, and studios alongside your library and AniList.",
                "search",
            ),
            _item(
                37, "improved", "Polished mpv menus",
                "Redesigned in-player menus for audio, subtitles, shaders, and playback speed in the app's glass look.",
                "cc", where="pc",
            ),
            _item(
                38, "improved", "Windows desktop polish",
                "Remembers window size and position, groups the player with the app in the taskbar, brings windows to the front, and opens notifications to the right page.",
                "tv", where="windows",
            ),
            _item(
                39, "improved", "Smoother PC and phone sync",
                "More reliable background progress sync between PC and phone, live loading notices, and scroll position kept when going back.",
                "refresh",
            ),
            _item(
                42, "improved", "Select episodes at a glance",
                "Selecting unfolds the whole season. Click or drag across the pictures, then mark, download, or delete them from the line above.",
                "checkc", where="pc",
            ),
            _item(
                43, "improved", "See when an episode is loading",
                "A ring turns in the middle of the player while the picture waits for more video, so a stall no longer looks like a still scene.",
                "play",
            ),
            _item(
                40, "fixed", "Security, updater, and multi-version fixes",
                "Added Content-Security-Policy headers, SHA-256 verification for ani-cli installs, safer multi-version episode deletion, and fixed MAL disconnect races.",
                "shield",
            ),
            _item(
                41, "fixed", "Subtitles you can read in time",
                "Lines that flashed by stay longer. Translated signs are at the top, speech at the bottom. Episodes that only showed translated signs get the full subtitles when another server has them; for downloads, see Library → Needs a look.",
                "cc",
            ),
        ],
    },
    {
        "key": "0.6",
        "version": "0.6",
        "date": "2026-12-09",
        "summary": "Built-in Browse tab, seek bar previews, custom and Easy-read subtitles, player profiles, and an overhauled phone player.",
        "items": [
            _item(
                17, "new", "Browse tab",
                "Browse AniList right inside AnimeHub — Trending, This season, Top 100, filters, clickable voice actors and studios, plus show trailers and rankings.",
                "compass", go={"label": "Browse", "view": "browse"},
            ),
            _item(
                18, "new", "Seek bar previews",
                "Hover the seek bar in mpv for borderless frame previews on local and online episodes, with instant previews for buffered stretches.",
                "play", where="pc", go={"label": "Player", "tab": "player"},
            ),
            _item(
                19, "new", "Custom and Easy-read subtitles",
                "Attach .srt, .ass, .ssa, .vtt, or .zip packs to any episode, and enable Easy-read styling with bundled Lexend and Atkinson Hyperlegible fonts.",
                "cc", go={"label": "Subtitles", "tab": "subs"},
            ),
            _item(
                20, "new", "Player and subtitle profiles",
                "Save and switch presets including YouTube, Netflix, Prime Video, and VLC keymaps across 40 bindable actions.",
                "keyb", where="pc", go={"label": "Player", "tab": "player"},
            ),
            _item(
                21, "new", "Rewatch runs",
                "Start explicit rewatch runs that keep your watched history intact and sync Repeating progress with AniList and MyAnimeList.",
                "refresh",
            ),
            _item(
                22, "new", "One-click ani-cli updates and firewall check",
                "In-app notices and one-click ani-cli upgrades on Linux, Windows, and Android, plus automatic firewall checks for phone remote.",
                "download", go={"label": "Online", "tab": "online"},
            ),
            _item(
                23, "improved", "Overhauled phone player and download to PC",
                "Controls moved onto the video with 90° rotation and fullscreen playback, plus queuing downloads on your paired PC.",
                "phone", where="android",
            ),
            _item(
                24, "fixed", "Stream resilience and stability sweep",
                "Automatic HLS segment retries and mid-episode reconnects, clearer VPN errors, and a full app-wide security and stability pass.",
                "shield",
            ),
        ],
    },
    {
        "key": "0.5",
        "version": "0.5",
        "date": "2026-11-16",
        "summary": "Standalone Android app, playlists, MyAnimeList support, and direct PC-to-phone sync.",
        "items": [
            _item(
                11, "new", "Standalone Android app",
                "Run AnimeHub directly on Android with an in-app player, local file access, Termux streaming, and in-app APK updates.",
                "phone",
            ),
            _item(
                12, "new", "Playlists",
                "Group shows into custom playlists with icons, colours, notes, and drag-and-drop ordering.",
                "list", go={"label": "Library", "view": "library"},
            ),
            _item(
                13, "new", "PC and phone sync",
                "Sync watch progress, stop points, and playlists directly between your PC and Android phone over Wi-Fi with no cloud server.",
                "refresh", go={"label": "Phone", "tab": "phone"},
            ),
            _item(
                14, "new", "MyAnimeList support",
                "Connect MyAnimeList alongside or instead of AniList, with two-way list and progress syncing.",
                "user", go={"label": "Account", "tab": "anilist"},
            ),
            _item(
                15, "new", "Stable and Unstable update channels",
                "Stay on numbered releases or switch to rolling Unstable builds with one-click updates in Settings.",
                "download", go={"label": "System", "tab": "data"},
            ),
            _item(
                16, "improved", "Year in review and Home polish",
                "Visual Year in review summary, sharper Home banners, and cleaner phone sheets.",
                "star", go={"label": "Journal", "view": "history"},
            ),
        ],
    },
    {
        "key": "0.4",
        "version": "0.4",
        "date": "2026-10-31",
        "summary": "Phone remote over Wi-Fi, airing calendar, mpv settings, and the first Windows release.",
        "items": [
            _item(
                6, "new", "Phone remote over Wi-Fi",
                "Pair a phone with a QR code to browse your library and control PC playback from the couch — off until enabled.",
                "phone", where="pc", go={"label": "Phone", "tab": "phone"},
            ),
            _item(
                7, "new", "Airing calendar",
                "See what's airing this week on Home and in the dedicated Calendar view.",
                "cal", go={"label": "Calendar", "view": "week"},
            ),
            _item(
                8, "new", "mpv settings and extra library folders",
                "Configure mpv directly in Settings with per-option fallbacks to your own mpv.conf, and add extra library folders on other drives.",
                "sliders", where="pc", go={"label": "Player", "tab": "player"},
            ),
            _item(
                9, "new", "Sharper banners and episode lengths",
                "Optional Upscayl banner upscaling and automatic episode duration reading from local files.",
                "banner", where="pc", go={"label": "Library", "tab": "library"},
            ),
            _item(
                10, "improved", "Windows build and per-show track memory",
                "First Windows zip build, remembered audio and subtitle tracks per show, and faster Library scrolling.",
                "tv",
            ),
        ],
    },
    {
        "key": "0.3",
        "version": "0.3",
        "date": "2026-10-25",
        "summary": "Complete visual redesign, Journal, opening/ending skip in mpv, and Linux AppImage.",
        "items": [
            _item(
                1, "new", "Complete visual redesign",
                "Rebuilt Home, Library, show pages, search palette, and Settings with dynamic per-show accent colours.",
                "star",
            ),
            _item(
                2, "new", "Journal and recommendations",
                "Track real watch history, stats, and monthly timelines in Journal, plus tailored AniList recommendations on Home.",
                "clock", go={"label": "Journal", "view": "history"},
            ),
            _item(
                3, "new", "Skip openings and endings",
                "In-player skip prompts and auto-skip powered by file chapters and optional AniSkip.",
                "play", go={"label": "Skipping", "tab": "skipping"},
            ),
            _item(
                4, "new", "Unified local and online streaming",
                "Stream and download missing episodes through ani-cli with seamless local-to-online auto-next.",
                "download",
            ),
            _item(
                5, "new", "Linux AppImage",
                "Single-file AppImage alongside the desktop wrapper and native Wayland support.",
                "disk", where="pc",
            ),
        ],
    },
]


def platform_name():
    if system.ANDROID:
        return "android"
    if system.WINDOWS:
        return "windows"
    return "linux"


def relevant(item, plat=None):
    """Whether an entry applies to this platform (for auto-popup & jump links)."""
    where = item.get("where")
    if not where:
        return True
    plat = plat or platform_name()
    if where == "pc":
        return plat in ("linux", "windows")
    return where == plat


def _active_releases():
    """Non-empty release buckets: skips an empty 'next' bucket on tagged Stable releases."""
    return [r for r in RELEASES if r.get("items")]


def latest_id(plat=None):
    """Highest entry id across active releases (or relevant to `plat`)."""
    best = 0
    for rel in _active_releases():
        for it in rel["items"]:
            if (plat is None or relevant(it, plat)) and it["id"] > best:
                best = it["id"]
    return best


def _previous_release_max_id():
    """Highest id before the current release bucket — baseline for upgrades from versions before What's new."""
    active = _active_releases()
    if len(active) < 2:
        return 0
    return max((it["id"] for rel in active[1:] for it in rel["items"]), default=0)


def raw_seen():
    """Stored whats_new_seen setting, or None if never recorded."""
    val = settings.get_setting("whats_new_seen")
    if val is None or val == "":
        return None
    try:
        return max(0, int(val))
    except (TypeError, ValueError):
        return None


def effective_seen():
    """Effective last-seen entry id. When unset (upgrading from an older version),
    anchors to the previous release so only the current release counts as new."""
    val = raw_seen()
    return _previous_release_max_id() if val is None else val


def _release_meta_for_id(id_):
    """Best (label, git_ref) for an entry id (e.g. 24 -> ('v0.6', 'v0.6'))."""
    for rel in _active_releases():
        ids = [it["id"] for it in rel["items"]]
        if ids and min(ids) <= id_ <= max(ids):
            if rel["version"]:
                v = f"v{rel['version']}"
                return v, v
            return "last build", None
    return "last version", None


def _current_meta(update_info=None):
    """Current running copy's (label, git_ref) for storing as future 'from' baseline."""
    active = _active_releases()
    is_unstable = bool(active and active[0]["key"] == "next")
    if update_info is not None:
        build = update_info.get("build")
        head = update_info.get("head")
        git_build = update_info.get("git_build")
    else:
        from . import update
        build = update.BUILD
        head = None if build else update.head()
        git_build = update.git_build() if head else None
    if is_unstable:
        num = (build or {}).get("number") or git_build
        sha = (build or {}).get("commit") or head or ""
        label = f"build {num}" if num else (f"commit {sha[:7]}" if sha else f"v{VERSION}")
        return label, (sha or None)
    ver = active[0]["version"] if active and active[0].get("version") else VERSION
    return f"v{ver}", f"v{ver}"


def _stored_json(key):
    raw = settings.get_setting(key)
    if not raw:
        return None
    try:
        val = json.loads(raw)
        return val if isinstance(val, dict) else None
    except ValueError:
        return None


def mark_seen(up_to=None, update_info=None, fresh=False):
    """Record that the user has seen highlights up to `up_to` (default: latest).
    When updating from an earlier seen id (not a fresh tour completion), snapshots
    the update range in `whats_new_last` so 'Since <prev>' stays viewable after
    dismissing."""
    top = latest_id()
    target = top if up_to is None else min(max(0, int(up_to)), top)
    prev = effective_seen()
    cur_raw = raw_seen()
    cur_label, cur_ref = _current_meta(update_info)
    if not fresh and prev < target:
        prev_ver = _stored_json("whats_new_ver") or {}
        if prev_ver.get("label") and prev_ver.get("label") != cur_label:
            from_label, from_ref = prev_ver["label"], prev_ver.get("ref")
        else:
            from_label, from_ref = _release_meta_for_id(prev)
        settings.set_setting("whats_new_last", json.dumps({
            "from_id": prev,
            "to_id": target,
            "from_label": from_label,
            "from_ref": from_ref,
        }))
    if cur_raw is None or target > cur_raw:
        settings.set_setting("whats_new_seen", str(target))
    settings.set_setting("whats_new_ver", json.dumps({"label": cur_label, "ref": cur_ref}))
    return target


def _compare_url(from_ref, to_ref, fallback):
    if from_ref and to_ref and from_ref != to_ref:
        return f"{REPO_URL}/compare/{from_ref}...{to_ref}"
    return fallback


def _github_url(rel, build_info, head_sha):
    if rel["key"] == "next":
        ref = (build_info or {}).get("commit") or head_sha
        base = rel.get("base")
        if ref and base:
            return f"{REPO_URL}/compare/v{base}...{ref}"
        return f"{REPO_URL}/releases/tag/unstable"
    return f"{REPO_URL}/releases/tag/v{rel['version']}"


def payload(update_info=None):
    """Structured What's new data for /api/settings (additive)."""
    plat = platform_name()
    active = _active_releases()
    seen = effective_seen()
    top = latest_id()
    if update_info is not None:
        build = update_info.get("build")
        head = update_info.get("head")
        git_build = update_info.get("git_build")
    else:
        from . import update
        build = update.BUILD
        head = None if build else update.head()
        git_build = update.git_build() if head else None
    is_unstable = bool(active and active[0]["key"] == "next")
    cur_label, cur_ref = _current_meta({"build": build, "head": head, "git_build": git_build})

    releases_out = []
    unseen_relevant = 0
    unseen_all = 0
    for rel in active:
        is_next = rel["key"] == "next"
        if is_next:
            num = (build or {}).get("number") or git_build
            sha = ((build or {}).get("commit") or head or "")[:7]
            if num:
                label = f"Unstable · build {num}"
                short = "Unstable"
            elif sha:
                label = f"Unstable · {sha}"
                short = "Unstable"
            else:
                label = f"Since v{rel.get('base') or VERSION}"
                short = "Unstable"
        else:
            label = f"v{rel['version']}"
            short = label

        items_out = []
        rel_unseen = 0
        for it in rel["items"]:
            is_new = it["id"] > seen
            rel_here = relevant(it, plat)
            if is_new:
                unseen_all += 1
                if rel_here:
                    unseen_relevant += 1
                    rel_unseen += 1
            entry = {
                "id": it["id"],
                "kind": it["kind"],
                "title": it["title"],
                "text": it["text"],
                "icon": it["icon"],
                "unseen": is_new,
                "relevant": rel_here,
            }
            if it.get("where"):
                entry["where"] = it["where"]
            if it.get("go") and rel_here:
                entry["go"] = dict(it["go"])
            items_out.append(entry)

        releases_out.append({
            "key": rel["key"],
            "version": rel["version"],
            "label": label,
            "short": short,
            "date": rel.get("date") or "",
            "summary": rel.get("summary") or "",
            "unstable": is_next,
            "unseen": rel_unseen,
            "max_id": max((it["id"] for it in rel["items"]), default=0),
            "ref": (cur_ref if is_next else f"v{rel['version']}"),
            "url": _github_url(rel, build, head),
            "items": items_out,
        })

    # "Since your last version" window: live while unseen, or remembered from the most recent update.
    since = None
    top_url = releases_out[0]["url"] if releases_out else f"{REPO_URL}/releases"
    if seen < top:
        prev_ver = _stored_json("whats_new_ver") or {}
        if prev_ver.get("label") and prev_ver.get("label") != cur_label:
            from_label, from_ref = prev_ver["label"], prev_ver.get("ref")
        else:
            from_label, from_ref = _release_meta_for_id(seen)
        from_id, to_id = seen, top
        since = {
            "from_id": from_id, "to_id": to_id,
            "from_label": from_label, "from_ref": from_ref, "to_ref": cur_ref,
            "url": _compare_url(from_ref, cur_ref, top_url),
        }
    else:
        last = _stored_json("whats_new_last")
        if last and isinstance(last.get("from_id"), int) and isinstance(last.get("to_id"), int) and last["from_id"] < last["to_id"]:
            from_id, to_id = last["from_id"], min(last["to_id"], top)
            from_label = str(last.get("from_label") or _release_meta_for_id(from_id)[0])
            from_ref = last.get("from_ref")
            since = {
                "from_id": from_id, "to_id": to_id,
                "from_label": from_label, "from_ref": from_ref, "to_ref": cur_ref,
                "url": _compare_url(from_ref, cur_ref, top_url),
            }

    if since is not None:
        all_items = [it for rel in releases_out for it in rel["items"] if since["from_id"] < it["id"] <= since["to_id"]]
        since["count"] = len(all_items)
        since["relevant"] = sum(1 for it in all_items if it["relevant"])
        if since["count"] == 0:
            since = None

    return {
        "latest": top,
        "seen": seen,
        "unseen": unseen_relevant,
        "unseen_all": unseen_all,
        "unstable": is_unstable,
        "platform": plat,
        "repo_url": REPO_URL,
        "cur_ref": cur_ref,
        "since": since,
        "releases": releases_out,
    }
