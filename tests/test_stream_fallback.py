"""Mirror/quality fallback when ani-cli's primary link fails to load (e.g. a
404 1080p variant in one server's master playlist while other servers work)."""

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError

from tests import support  # noqa: F401
from animehub import anicli, database, downloader, library, phoneplay, player, streaming, system
from animehub.config import CONFIG, apply_config, config


# Minimal fake ani-cli modelling 5.2's select_quality + --no-detach +
# change_quality loop (including prefix-colliding server names: VidPlay vs Vid).
FAKE_ANICLI_52 = r"""#!/bin/sh
version_number="5.2.0"
mode="${ANI_CLI_MODE:-sub}"
quality="${ANI_CLI_QUALITY:-best}"
player_function="${ANI_CLI_PLAYER:-mpv}"
player_extra_flags="${ANI_CLI_PLAYER_FLAGS:-""}"
menu_program="${ANI_CLI_MENU:-fzf}"
no_detach=0
exit_after_play=0
ep_no=""
while [ $# -gt 0 ]; do
    case "$1" in
        --no-detach) no_detach=1 ;;
        --exit-after-play) exit_after_play=1; no_detach=1 ;;
        -e) ep_no="$2"; shift ;;
        -d) player_function="download" ;;
        -V) printf '%s\n' "$version_number"; exit 0 ;;
    esac
    shift
done

nth() {
    _stdin=$(cat -)
    _prompt="$1"
    _line=$(printf '%s' "$_stdin" | "$menu_program" "$_prompt" | cut -d ' ' -f 1)
    [ -n "$_line" ] || return 1
    printf '%s' "$_stdin" | grep -E "^${_line}(\$|[[:space:]])" || return 1
}

links=$(cat <<'EOF'
1080p HD-2 >https://bad1.example/ep6-1080.m3u8|https://ref1.example/|https://ref1.example|1||https://sub.example/en.vtt
1080p VidPlay >https://bad2.example/ep6-1080.m3u8|https://ref2.example/|https://ref2.example|1||https://sub.example/en.vtt
1080p Vid >https://good.example/ep6-1080.m3u8|https://ref3.example/|https://ref3.example|1|https://good.example/audio.m3u8|https://sub.example/en.vtt
720p Vidstream-1 >https://good720.example/ep6-720.m3u8|https://ref1.example/|https://ref1.example|1||https://sub.example/en.vtt
720p HD-2 >https://good720b.example/ep6-720.m3u8|https://ref1.example/|https://ref1.example|1||https://sub.example/en.vtt
360p Vid >https://good360.example/ep6-360.m3u8|https://ref3.example/|https://ref3.example|1||https://sub.example/en.vtt
EOF
)

select_quality() {
    case "$1" in
        best) _result=$(printf '%s' "$links" | head -n 1) ;;
        worst) _result=$(printf '%s' "$links" | grep -E '^[0-9]{3,4}' | tail -n 1) ;;
        *) _result=$(printf '%s' "$links" | grep -m 1 -F "$1") ;;
    esac
    [ -z "$_result" ] && _result=$(printf '%s' "$links" | head -n 1)
    IFS='|' read -r _result refr origin hls audio_link sub_link <<EOF
$_result
EOF
    video_link=$(printf '%s' "$_result" | cut -d '>' -f 2)
}

printf '1 Call of the Night Season 2\n' | "$menu_program" "Select anime: " >/dev/null || exit 1
[ -n "$ep_no" ] || printf '5\n6\n' | "$menu_program" "Select episode: " >/dev/null || exit 1

select_quality "$quality"

play_once() {
    if [ "$player_function" = "download" ]; then
        if [ -n "$FAKE_DL_LOG" ]; then printf '%s\n' "$video_link" >>"$FAKE_DL_LOG"; fi
        case "$video_link" in
            *good.example*)
                printf 'video' >"$ANI_CLI_DOWNLOAD_DIR/Call of the Night Season 2 Episode ${ep_no}.mp4"
                exit 0
                ;;
            *)
                printf 'ERROR: HTTP Error 404: Not Found\n' >&2
                exit 1
                ;;
        esac
    fi
    # shellcheck disable=SC2086
    "$player_function" --referrer="$refr" --http-header-fields="Origin: $origin" \
        ${audio_link:+--audio-file="$audio_link"} ${sub_link:+--sub-file="$sub_link"} \
        $player_extra_flags "$video_link"
    mpv_rc=$?
    [ "$exit_after_play" = 1 ] && exit "$mpv_rc"
}

play_once
[ "$player_function" = "download" ] && exit 0

while cmd=$(printf "next\nreplay\nprevious\nselect\nchange_quality\nquit" | nth "Playing episode $ep_no of Call of the Night Season 2... "); do
    case "$cmd" in
        change_quality)
            new_quality="$(printf '%s' "$links" | sed 's| >.*||' | "$menu_program" "Select Quality: ")"
            [ -z "$new_quality" ] && { printf '\033[1;31mNo quality selected\033[0m\n' >&2; exit 1; }
            select_quality "$new_quality"
            ;;
        *)
            exit 0
            ;;
    esac
    play_once
done
"""


class FallbackDetectionAndOrdering(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        anicli._anicli_checks.clear()
        anicli._anicli_fallbacks.clear()

    def _fake(self, text, binary=False):
        p = Path(self.dir.name) / "ani-cli"
        p.write_bytes(text if binary else text.encode())
        os.utime(p, ns=(len(anicli._anicli_fallbacks) + 10, len(anicli._anicli_fallbacks) + 10))
        patch = mock.patch.object(anicli, "anicli_path", return_value=str(p))
        patch.start()
        self.addCleanup(patch.stop)
        return p

    def test_can_fallback_detects_52_script(self):
        self._fake(FAKE_ANICLI_52)
        self.assertTrue(anicli.can_fallback())

    def test_can_fallback_false_for_minimal_or_binary(self):
        self._fake("#!/bin/sh\nANI_CLI_MENU=1\n")
        self.assertFalse(anicli.can_fallback())
        self._fake(b"\x7fELF\x02\x01", binary=True)
        self.assertFalse(anicli.can_fallback())

    def test_order_quality_fallbacks_best_dedupes_and_skips_first(self):
        qs = ["1080p HD-2", "1080p HD-2", "1080p VidPlay", "1080p Vid", "720p HD-2"]
        self.assertEqual(anicli.order_quality_fallbacks(qs, "best"),
                         ["1080p VidPlay", "1080p Vid", "720p HD-2"])

    def test_order_quality_fallbacks_prefers_same_resolution_then_others(self):
        qs = ["1080p HD-2", "720p Vidstream-1", "720p HD-2", "720p Vid", "480p HD-1"]
        self.assertEqual(anicli.order_quality_fallbacks(qs, "720"),
                         ["720p HD-2", "720p Vid", "1080p HD-2", "480p HD-1"])

    def test_order_quality_fallbacks_worst_walks_up(self):
        qs = ["1080p HD-2", "720p HD-2", "360p Vid", "default Auto"]
        self.assertEqual(anicli.order_quality_fallbacks(qs, "worst"),
                         ["default Auto", "720p HD-2", "1080p HD-2"])


@unittest.skipIf(system.WINDOWS, "POSIX shell fake ani-cli tests")
class MenuFallbackFlow(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)
        data = self.root / "data"
        data.mkdir(parents=True, exist_ok=True)
        apply_config(dict(CONFIG, data_dir=data))
        database.init_db()
        self.fake_anicli = self.root / "ani-cli"
        self.fake_anicli.write_text(FAKE_ANICLI_52, encoding="utf-8")
        self.fake_anicli.chmod(0o755)
        anicli._anicli_checks.clear()
        anicli._anicli_fallbacks.clear()
        self.patch = mock.patch.object(anicli, "anicli_path", return_value=str(self.fake_anicli))
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def _write_player(self, body):
        p = self.root / "fake-mpv.sh"
        p.write_text("#!/bin/sh\n" + body, encoding="utf-8")
        p.chmod(0o755)
        return p

    def test_skips_broken_mirrors_and_avoids_vid_vidplay_prefix_collision(self):
        log = self.root / "calls.log"
        sock = self.root / "p.sock"
        fake_mpv = self._write_player(f"""
url=""
for a; do url="$a"; done
printf '%s\\n' "$url" >> "{log}"
case "$url" in
    *good.example*)
        : > "$HUB_ANICLI_PLAYED"
        exit 0
        ;;
    *)
        printf '{{"reason":"error","error":"loading failed"}}' > "$HUB_ANICLI_EOF"
        exit 2
        ;;
esac
""")
        link = {"query": "Call of the Night Season 2", "title": "Call of the Night Season 2", "idx": 1, "mode": "sub"}
        env = anicli.anicli_env(link, ANI_CLI_PLAYER=str(fake_mpv), ANI_CLI_QUALITY="best",
                                **anicli.fallback_env(sock))
        proc = anicli.anicli_spawn(["--no-detach", "-e", "6", link["query"]], env, subprocess.PIPE, subprocess.PIPE)
        _, err = proc.communicate(timeout=15)
        anicli.anicli_release(proc)
        self.assertEqual(proc.returncode, 0, err.decode(errors="replace"))
        self.assertEqual(log.read_text().splitlines(), [
            "https://bad1.example/ep6-1080.m3u8",
            "https://bad2.example/ep6-1080.m3u8",
            "https://good.example/ep6-1080.m3u8",
        ])

    def test_user_quit_during_load_does_not_retry_other_mirrors(self):
        log = self.root / "calls.log"
        sock = self.root / "p.sock"
        # User presses q while loading: exit 0 and NO .eof error marker.
        fake_mpv = self._write_player(f"""
url=""
for a; do url="$a"; done
printf '%s\\n' "$url" >> "{log}"
exit 0
""")
        link = {"query": "Call of the Night Season 2", "title": "Call of the Night Season 2", "idx": 1, "mode": "sub"}
        env = anicli.anicli_env(link, ANI_CLI_PLAYER=str(fake_mpv), ANI_CLI_QUALITY="best",
                                **anicli.fallback_env(sock))
        proc = anicli.anicli_spawn(["--no-detach", "-e", "6", link["query"]], env, subprocess.PIPE, subprocess.PIPE)
        proc.communicate(timeout=15)
        anicli.anicli_release(proc)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(log.read_text().splitlines(), ["https://bad1.example/ep6-1080.m3u8"])

    def test_all_mirrors_failing_exits_nonzero(self):
        log = self.root / "calls.log"
        sock = self.root / "p.sock"
        fake_mpv = self._write_player(f"""
url=""
for a; do url="$a"; done
printf '%s\\n' "$url" >> "{log}"
printf '{{"reason":"error","error":"loading failed"}}' > "$HUB_ANICLI_EOF"
exit 2
""")
        link = {"query": "Call of the Night Season 2", "title": "Call of the Night Season 2", "idx": 1, "mode": "sub"}
        env = anicli.anicli_env(link, ANI_CLI_PLAYER=str(fake_mpv), ANI_CLI_QUALITY="best",
                                **anicli.fallback_env(sock))
        env["HUB_ANICLI_RETRY_MAX"] = "3"
        proc = anicli.anicli_spawn(["--no-detach", "-e", "6", link["query"]], env, subprocess.PIPE, subprocess.PIPE)
        proc.communicate(timeout=15)
        anicli.anicli_release(proc)
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(len(log.read_text().splitlines()), 3)

    def test_played_then_mid_stream_error_leaves_eof_intact_and_quits(self):
        log = self.root / "calls.log"
        sock = self.root / "p.sock"
        fake_mpv = self._write_player(f"""
url=""
for a; do url="$a"; done
printf '%s\\n' "$url" >> "{log}"
: > "$HUB_ANICLI_PLAYED"
printf '{{"reason":"error","pos":300,"dur":1400}}' > "$HUB_ANICLI_EOF"
exit 0
""")
        link = {"query": "Call of the Night Season 2", "title": "Call of the Night Season 2", "idx": 1, "mode": "sub"}
        env = anicli.anicli_env(link, ANI_CLI_PLAYER=str(fake_mpv), ANI_CLI_QUALITY="best",
                                **anicli.fallback_env(sock))
        proc = anicli.anicli_spawn(["--no-detach", "-e", "6", link["query"]], env, subprocess.PIPE, subprocess.PIPE)
        proc.communicate(timeout=15)
        anicli.anicli_release(proc)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(len(log.read_text().splitlines()), 1)
        self.assertTrue(system.ipc_eof(sock).exists())

    def test_phoneplay_collects_and_picks_first_reachable_mirror(self):
        link = {"query": "Call of the Night Season 2", "title": "Call of the Night Season 2", "idx": 1, "mode": "sub"}

        class _OkResp:
            status = 200
            def read(self, n=-1): return b"#EXTM3U"
            def __enter__(self): return self
            def __exit__(self, *a): pass

        probed = []
        def fake_open(base, req, timeout=8):
            probed.append(req.full_url)
            if "bad1.example" in req.full_url or "bad2.example" in req.full_url:
                raise HTTPError(req.full_url, 404, "Not Found", {}, None)
            return _OkResp()

        with mock.patch.object(phoneplay, "_inside", return_value=False), \
                mock.patch.object(phoneplay, "_relay_open_url", side_effect=fake_open):
            got, err = phoneplay._run_capture(link, "6", "sub")
        self.assertIsNone(err)
        self.assertIsNotNone(got)
        self.assertEqual(got["url"], "https://good.example/ep6-1080.m3u8")
        self.assertEqual(got["audio"], "https://good.example/audio.m3u8")
        self.assertEqual(probed, [
            "https://bad1.example/ep6-1080.m3u8",
            "https://bad2.example/ep6-1080.m3u8",
            "https://good.example/ep6-1080.m3u8",
            "https://good.example/audio.m3u8",
        ])

    def test_downloader_falls_back_past_404_mirrors(self):
        dest = self.root / "dl"
        dest.mkdir()
        dl_log = self.root / "dl.log"
        link = {"media_id": 175914, "query": "Call of the Night Season 2",
                "title": "Call of the Night Season 2", "idx": 1, "mode": "sub",
                "episodes": ["6"], "meta": {"title": "Call of the Night Season 2"}}
        job = {"id": 1, "media_id": 175914, "token": "6", "mode": "sub",
               "show": "Call of the Night Season 2", "dest": str(dest),
               "status": "running", "percent": 0, "error": None}
        with mock.patch.dict(os.environ, {"FAKE_DL_LOG": str(dl_log)}), \
                mock.patch.object(downloader, "_dl_adopt"):
            downloader._dl_fetch(job, link, dest, had_file=False, created=False)
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["percent"], 100)
        self.assertTrue((dest / "Call of the Night Season 2 Episode 6.mp4").is_file())
        self.assertEqual(dl_log.read_text().splitlines(), [
            "https://bad1.example/ep6-1080.m3u8",
            "https://bad2.example/ep6-1080.m3u8",
            "https://good.example/ep6-1080.m3u8",
        ])

    def test_watch_process_survives_socket_reconnect_on_mirror_switch(self):
        # Simulate ani-cli running mpv #1 (opens socket, never reports time-pos,
        # exits) and then mpv #2 (opens the same socket, reports time-pos, exits 0).
        sock = self.root / "watch.sock"
        helper = self.root / "fake_multi_mpv.py"
        helper.write_text(r"""
import json, os, socket, sys, time
from pathlib import Path

sock_path = sys.argv[1]
played_path = Path(sys.argv[2])

def run_server(report_time):
    try:
        os.unlink(sock_path)
    except OSError:
        pass
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.bind(sock_path)
    s.listen(5)
    s.settimeout(0.2)
    deadline = time.time() + 5
    served_time = False
    while time.time() < deadline:
        try:
            conn, _ = s.accept()
        except socket.timeout:
            if report_time and served_time and played_path.exists():
                break
            continue
        with conn:
            data = conn.recv(4096).decode(errors="replace")
            for line in data.splitlines():
                try:
                    cmd = json.loads(line).get("command", [])
                except ValueError:
                    continue
                if cmd[:2] == ["get_property", "time-pos"]:
                    if report_time:
                        served_time = True
                        conn.sendall(b'{"data":12.5,"error":"success"}\n')
                    else:
                        conn.sendall(b'{"error":"property unavailable"}\n')
                elif cmd[:2] == ["get_property", "duration"]:
                    conn.sendall(b'{"data":120.0,"error":"success"}\n' if report_time else b'{"error":"property unavailable"}\n')
                else:
                    conn.sendall(b'{"data":null,"error":"success"}\n')
        if not report_time:
            break
    s.close()
    try:
        os.unlink(sock_path)
    except OSError:
        pass

run_server(False)
time.sleep(0.15)
run_server(True)
""", encoding="utf-8")
        ep_id = "stream:175914:6"
        played_marker = system.ipc_played(sock)
        proc = subprocess.Popen([sys.executable, str(helper), str(sock), str(played_marker)])
        with player._active_lock:
            player._active.clear()
            player._session_error.update(ep_id=None, error=None, ts=0.0)
            player._active[ep_id] = {"proc": proc, "ep_id": ep_id, "show_title": "Call of the Night Season 2",
                                     "label": "E6", "percent": 0, "version": 0, "loading": True, "mode": "sub", "gen": 1}
        saved = []
        with mock.patch.object(player, "save_position", side_effect=lambda *a: saved.append(a)), \
                mock.patch.object(player, "next_up", return_value={"id": None, "source": None}), \
                mock.patch.object(player, "send_skips"), \
                mock.patch.object(player, "send_info"), \
                mock.patch.object(player, "screenshots_folder"):
            player.watch_process(proc, ep_id, sock, startup=10, failure=lambda rc: f"failed {rc}")
        self.assertTrue(any(pos == 12.5 for _, pos, _ in saved), f"expected saved pos 12.5, got {saved}")
        self.assertIsNone(player._session_error["error"])


# ani-cli 5.2's search -> episode path as the probe sees it: nth() takes a
# one-line list without calling ANI_CLI_MENU (/usr/bin/ani-cli:23), and the
# debug player still looks the picked episode up in $mode
# (`miruro_media "$ep_no" "$mode" || die "No sources found for $mode!"`).
# FAKE_RESULTS: search titles, one per line; FAKE_EPS: episode numbers;
# FAKE_MODES: languages that have a video; FAKE_EP_FAIL: die after the search.
FAKE_ANICLI_PICKS = r"""#!/bin/sh
# ANI_CLI_MENU ANI_CLI_PLAYER_FLAGS ANI_CLI_PLAYER ANI_CLI_MODE ANI_CLI_QUALITY "Select anime" "Select episode"
version_number="5.2.0"
[ "$1" = "-V" ] && { echo 5.2.0; exit 0; }
die() { printf "\33[2K\r\033[1;31m%s\033[0m\n" "$*" >&2; exit 1; }
mode="${ANI_CLI_MODE:-sub}"
[ -n "$FAKE_LOG" ] && printf '%s\n' "$*" >>"$FAKE_LOG"
nth() {
    _stdin=$(cat -)
    [ -z "$_stdin" ] && return 1
    _line_count="$(printf "%s\n" "$_stdin" | wc -l | tr -d "[:space:]")"
    [ "$_line_count" -eq 1 ] && printf "%s" "$_stdin" | cut -f 2,3 && return 0
    _line=$(printf "%s" "$_stdin" | cut -f 1,3 | tr '\t' ' ' | "$ANI_CLI_MENU" "$1" | cut -d " " -f 1)
    [ -n "$_line" ] || return 1
    printf "%s" "$_stdin" | grep -E '^'"${_line}"'($|[[:space:]])' | cut -f 2,3 || return 1
}
anime_list=$(printf '%s\n' "$FAKE_RESULTS" | awk 'NF { printf "id%d\t%s\n", NR, $0 }')
[ -z "$anime_list" ] && die "No results found!"
result=$(printf "%s" "$anime_list" | nl -w 2 | sed 's/^[[:space:]]//' | nth "Select anime: ")
[ -z "$result" ] && die "Invalid anime selection"
[ -n "$FAKE_EP_FAIL" ] && die "$FAKE_EP_FAIL"
ep_list=$(printf '%s\n' $FAKE_EPS)
ep_no=$(printf "%s" "$ep_list" | nth "Select episode: ")
[ -z "$ep_no" ] && die "Invalid episode selection"
case " $FAKE_MODES " in *" $mode "*) ;; *) die "No sources found for $mode!" ;; esac
exit 0
"""


@unittest.skipIf(system.WINDOWS, "POSIX shell fake ani-cli tests")
class EpisodeProbeLonePicks(unittest.TestCase):
    """Second-pass review S7-2/S7-3: what ani-cli picks by itself (a lone
    episode, a lone search hit) must neither fail a link nor slip past it."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)
        data = self.root / "data"
        data.mkdir(parents=True, exist_ok=True)
        apply_config(dict(CONFIG, data_dir=data))
        database.init_db()
        fake = self.root / "ani-cli"
        fake.write_text(FAKE_ANICLI_PICKS, encoding="utf-8")
        fake.chmod(0o755)
        anicli._anicli_checks.clear()
        self.log = self.root / "runs.log"
        for p in (mock.patch.object(anicli, "anicli_path", return_value=str(fake)),
                  mock.patch.object(anicli, "stream_prefs", return_value={"quality": "best", "mode": "sub"})):
            p.start()
            self.addCleanup(p.stop)

    def fake(self, results, eps="1", modes="sub", ep_fail=""):
        p = mock.patch.dict(os.environ, {"FAKE_RESULTS": "\n".join(results), "FAKE_EPS": eps,
                                         "FAKE_MODES": modes, "FAKE_EP_FAIL": ep_fail,
                                         "FAKE_LOG": str(self.log)})
        p.start()
        self.addCleanup(p.stop)

    def runs(self):
        return len(self.log.read_text().splitlines()) if self.log.exists() else 0

    # S7-2: a one-episode release with no video in the probe's language
    def test_a_movie_with_no_dub_is_still_found_in_dub(self):
        self.fake(["Some Movie", "Some Movie Part 2"], modes="sub")
        link = {"query": "Some Movie", "title": "Some Movie", "idx": 1}
        self.assertEqual(anicli.anicli_episodes(dict(link, mode="dub")), ["1"])
        self.assertEqual(anicli.anicli_episodes(dict(link, mode="sub")), ["1"])

    def test_a_dub_only_movie_is_still_found_in_sub(self):
        self.fake(["Some Movie", "Some Movie Part 2"], modes="dub")
        self.assertEqual(anicli.anicli_episodes({"query": "Some Movie", "title": "Some Movie", "idx": 1,
                                                 "mode": "sub"}), ["1"])

    def test_dub_preference_links_a_sub_only_movie(self):
        self.fake(["Some Movie", "Some Movie Part 2"], modes="sub")
        m = {"id": 1, "title": {"english": "Some Movie", "romaji": "Some Movie"}, "synonyms": [],
             "format": "MOVIE", "status": "FINISHED", "episodes": 1}
        with mock.patch.object(anicli, "stream_prefs", return_value={"quality": "best", "mode": "dub"}):
            self.assertEqual(streaming.stream_match(m), ("Some Movie", "Some Movie", 1, ["1"]))
            with mock.patch.object(streaming, "stream_meta", return_value={"poster": "p"}):
                r = streaming.stream_link_set(1, "Some Movie", "Some Movie", 1)
        self.assertEqual(r["episodes"], 1)
        self.assertEqual(streaming.stream_link_get(1)["mode"], "dub")

    def test_other_failures_after_the_search_still_fail(self):
        # A network error while reading the episode is no verdict.
        self.fake(["Some Movie", "Some Movie Part 2"], ep_fail="Connection error: could not fetch x")
        with self.assertRaisesRegex(anicli.AniCliError, "Connection error"):
            anicli.anicli_episodes({"query": "Some Movie", "title": "Some Movie", "idx": 1, "mode": "dub"})

    def test_a_listed_episode_list_is_unchanged(self):
        self.fake(["Some Show", "Some Show Season 2"], eps="1 2 3", modes="")
        self.assertEqual(anicli.anicli_episodes({"query": "Some Show", "title": "Some Show Season 2",
                                                 "idx": 2, "mode": "dub"}), ["1", "2", "3"])
        self.assertEqual(self.runs(), 1)  # the normal path probes once, nothing more

    # S7-3: a titled link answered by a lone, unchecked search hit
    def test_a_titled_link_refuses_a_lone_hit(self):
        self.fake(["Some Show"], eps="1 2 3")
        with self.assertRaisesRegex(anicli.AniCliError, "no longer finds"):
            anicli.anicli_episodes({"query": "Some Show Season 2", "title": "Some Show Season 2", "idx": 1})

    def test_a_titled_lone_hit_movie_with_no_dub_is_refused_too(self):
        self.fake(["Other Movie"], modes="sub")
        with self.assertRaisesRegex(anicli.AniCliError, "no longer finds"):
            anicli.anicli_episodes({"query": "Some Movie", "title": "Some Movie", "idx": 1, "mode": "dub"})

    def test_an_untitled_link_still_takes_its_lone_hit(self):
        self.fake(["Some Show"], eps="1 2 3")
        self.assertEqual(anicli.anicli_episodes({"query": "Some Show", "title": None, "idx": 1}),
                         ["1", "2", "3"])

    def test_refresh_rematches_instead_of_storing_the_lone_hits_episodes(self):
        self.fake(["Some Show", "Some Show Season 2"], eps="1 2 3 4 5 6 7 8 9 10 11 12")
        with mock.patch.object(streaming, "stream_meta", return_value={"poster": "p"}):
            streaming.stream_link_set(7, "Some Show Season 2", "Some Show Season 2", 2, mode="sub")
        self.fake(["Some Show"], eps="1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20 21 22 23 24")
        with mock.patch.object(streaming, "stream_autolink",
                               return_value={"episodes": ["1", "2"]}) as rematch:
            r = streaming.stream_refresh(7)
        rematch.assert_called_once_with(7, rematch=True)
        self.assertEqual(r["episodes"], 2)
        self.assertEqual(len(streaming.stream_link_get(7)["episodes"]), 12)

    def test_switching_to_dub_probes_episode_source_and_reverts_when_sub_only(self):
        """S7-1: clicking Dub on a sub-only show fails immediately instead of
        saving dub and failing later on Play."""
        self.fake(["Some Show", "Some Show Season 2"], eps="1 2 3", modes="sub")
        with mock.patch.object(streaming, "stream_meta", return_value={"poster": "p"}):
            streaming.stream_link_set(11, "Some Show", "Some Show", 1, mode="sub")
        # Dub probe fails -> error, mode stays sub.
        with mock.patch.object(anicli, "anicli_has_source", return_value=False) as probe:
            r = streaming.stream_switch_mode(11, "dub")
        probe.assert_called_once()
        self.assertIn("No dubbed version", r["error"])
        self.assertEqual(streaming.stream_link_get(11)["mode"], "sub")
        # Dub probe succeeds -> mode switches to dub.
        with mock.patch.object(anicli, "anicli_has_source", return_value=True):
            r2 = streaming.stream_switch_mode(11, "dub")
        self.assertTrue(r2.get("ok"), r2)
        self.assertEqual(streaming.stream_link_get(11)["mode"], "dub")
        # Outdated ani-cli or network failure is surfaced, never masked as "No subbed/dubbed version".
        with mock.patch.object(streaming, "stream_refresh",
                               side_effect=anicli.AniCliError("ani-cli 5.1.0 is too old", needs_upgrade=True)):
            r3 = streaming.stream_switch_mode(11, "sub")
        self.assertTrue(r3.get("anicli_update"), r3)
        self.assertIn("too old", r3["error"])
        self.assertEqual(streaming.stream_link_get(11)["mode"], "dub")
        # Friendly stream error message for no dub sources.
        msg = streaming.friendly_stream_error("No sources found for dub!")
        self.assertIn("English dub", msg)


if __name__ == "__main__":
    unittest.main()
