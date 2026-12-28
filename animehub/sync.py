"""AniList write outbox and connect-time reconciliation."""

import json
import threading
import time

from . import anicli, anilist, database, library, mapping, progress, settings, streaming, util


# --- Durable write outbox (TODO 14, Decision 18.4 + 24) ---------------------
# One row per unsent intent: {patch, favourite?} for a media. Enqueued when
# the connected write fails transiently (offline / AniList 5xx) or when auth
# is mid-recovery (held dormant — Decision 24). Validation failures are never
# queued (they would fail forever); the local curation overlay already holds
# the user's change either way, so nothing is lost while the row waits.
# Rows are account-bound at enqueue (Decision 24): reconnect with the same
# account flushes them, a different account discards them with a warning.

OUTBOX_BACKOFF = [30, 60, 120, 300, 900, 1800]
OUTBOX_MAX_ATTEMPTS = 8
_outbox_wake = threading.Event()


def outbox_wake():
    """Wake the background flush thread immediately when new work is queued."""
    _outbox_wake.set()


def outbox_enqueue(media_id, patch=None, favourite=None, verify=None, account=None, wake=True):
    """`verify` ({"add": bool}) marks a progress guess queued without a
    fresh AniList list — outbox_verify settles it before it is sent.
    `account` is who the change is for, read before the service was asked;
    without it, the account in use — or, when the failed call just ended
    that login, the account it belonged to (Decision 24: a row must never
    lose its account, or a different account's connect would send it)."""
    if account is None:
        account = anilist.account_id()
    if account is None:
        account = anilist.cleared_account_id()
    payload = {"patch": patch or {}, "account_id": account}
    if favourite is not None:
        payload["favourite"] = bool(favourite)
    if verify is not None:
        payload["verify"] = verify
    with database.db() as c:
        c.execute("INSERT INTO outbox(media_id,payload,account_id,created)"
                  " VALUES(?,?,?,?)",
                  (media_id, json.dumps(payload), account, util.utc_stamp()))
    if wake:
        outbox_wake()


def outbox_defer(show_id, eps, manual):
    """TODO 59: watched episodes of a folder whose seasons can't be mapped
    to entries yet, kept as one row per folder (media_id 0: no entry known
    yet) until progress.replay_deferred can sync them. Later marks on the
    same folder join its row (per account: Decision 24)."""
    account = anilist.account_id()
    with database.db() as c:
        for row_id, payload_s in c.execute(
            "SELECT id, payload FROM outbox WHERE media_id=0 AND account_id IS ?",
            (account,),
        ).fetchall():
            payload = json.loads(payload_s)
            if payload.get("resync") == show_id:
                payload["eps"] = sorted(set(payload["eps"]) | set(eps))
                payload["manual"] = payload.get("manual") or bool(manual)
                c.execute("UPDATE outbox SET payload=? WHERE id=?", (json.dumps(payload), row_id))
                return
        c.execute("INSERT INTO outbox(media_id,payload,account_id,created) VALUES(0,?,?,?)",
                  (json.dumps({"resync": show_id, "eps": sorted(eps), "manual": bool(manual),
                               "account_id": account}),
                   account, util.utc_stamp()))


def _delete_sent(row_id, payload_s):
    """Drop a row the flush settled — only while it still holds what the
    flush read: a mark that raised or joined it meanwhile goes next pass."""
    with database.db() as c:
        c.execute("DELETE FROM outbox WHERE id=? AND payload=?", (row_id, payload_s))


def outbox_count():
    with database.db() as c:
        return c.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]


def outbox_fail(row_id, attempts, error, transient=False):
    """Backoff schedule for failed rows. A transient failure (offline,
    AniList down) retries forever at the backoff cap — an outage is not a
    poison row (Decision 34; the 2026-10-21 outage outlasted the 8 tries).
    A rejected row is dropped after the final attempt with a loud log — the
    local overlay keeps the user's change, and a poison row must not block
    the queue forever."""
    n = attempts + 1
    if not transient and n >= OUTBOX_MAX_ATTEMPTS:
        with database.db() as c:
            c.execute("DELETE FROM outbox WHERE id=?", (row_id,))
        util.log("outbox: dropped entry %s after %d attempts — %s" % (row_id, n, error))
        return
    err_s = ("transient: %s" % error) if transient else str(error)
    with database.db() as c:
        c.execute("UPDATE outbox SET attempts=?, next_try=?, last_error=? WHERE id=?",
                  (n, time.time() + OUTBOX_BACKOFF[min(n, len(OUTBOX_BACKOFF)) - 1],
                   err_s[:300], row_id))


def outbox_verify(payload, remote):
    """The patch to send for a verify row, given its entry on the live list
    (None = not on the list; one on Planning moves to Watching), or None
    when there is nothing to send: AniList already has this progress or
    more, or the entry is unlisted and auto-add was off when the row was
    queued. A rewatch verify row flips Completed -> Rewatching when below
    the entry total."""
    p = payload["patch"].get("progress")
    if remote is not None:
        if payload["verify"].get("rewatch"):
            total = remote.get("episodes")
            if remote.get("status") == "COMPLETED":
                return {"status": "REPEATING", "progress": p} if (not total or p < total) else None
            if remote.get("status") == "REPEATING":
                return {"progress": p} if p > (remote.get("progress") or 0) else None
        if (remote.get("progress") or 0) >= p:
            return None
        return {"status": "CURRENT", "progress": p} if remote.get("status") == "PLANNING" else {"progress": p}
    return {"status": "CURRENT", "progress": p} if payload["verify"].get("add") else None


_flush_lock = threading.Lock()
_media_locks_guard = threading.Lock()
_media_locks = {}


def media_save_lock(media_id):
    """Per-media lock serializing a direct editor save (+ outbox trim)
    against an in-flight outbox flush for the same media_id (S2-sync-2),
    without blocking saves on unrelated shows."""
    with _media_locks_guard:
        lk = _media_locks.get(media_id)
        if lk is None:
            lk = threading.Lock()
            _media_locks[media_id] = lk
        return lk


def outbox_items():
    """The sync chip's list (TODO 14): every queued change with a title, what
    it changes and why it is still waiting. `state` is "waiting" (not tried
    yet), "retrying" (AniList unreachable or limiting) or "seasons" (marks
    waiting for the folder's season map, TODO 59)."""
    active = anilist.account_id()
    with database.db() as c:
        rows = c.execute("SELECT id, media_id, payload, attempts, next_try, created, account_id"
                         " FROM outbox ORDER BY id").fetchall()
        if not rows:  # nothing queued (the usual case): no titles to look up
            return []
        media = c.execute("SELECT id, data FROM media").fetchall()
        titles = dict(c.execute("SELECT media_id, title FROM stream_links WHERE title IS NOT NULL"))
        titles.update(c.execute("SELECT anilist_id, title FROM shows_meta"
                                " WHERE anilist_id IS NOT NULL AND title IS NOT NULL"))
        folders = dict(c.execute("SELECT show_id, title FROM shows_meta WHERE title IS NOT NULL"))
    for mid, data in media:
        t = (json.loads(data).get("title") or {})
        if t.get("english") or t.get("romaji"):
            titles[mid] = t.get("english") or t.get("romaji")
    for e in (anilist.anilist_cache_stale() or {}).get("entries", []):
        if e.get("title"):
            titles[e["id"]] = e["title"]
    out = []
    for row_id, media_id, payload_s, attempts, next_try, created, account in rows:
        try:
            payload = json.loads(payload_s)
        except ValueError:
            payload = {}
        item = {"id": row_id, "media_id": media_id or None, "created": created,
                "state": "seasons" if "resync" in payload else "retrying" if attempts else "waiting",
                "retry_in": max(0, int(next_try - time.time())) if attempts else 0}
        if account is not None and str(account) != str(active) and not _paused_for(payload):
            # Decision 75 (additive): queued for the paused account; it
            # goes out when that one is in use again. Plain edits go out
            # to it now (Decision 83).
            item["state"], item["held_for"] = "account", "MyAnimeList" if _is_mal(account) else "AniList"
        if "resync" in payload:
            item["title"] = folders.get(payload["resync"]) or "A show in your library"
            item["eps"] = len(payload.get("eps") or [])
        else:
            item["title"] = titles.get(media_id) or "AniList entry %d" % media_id
            item["patch"] = payload.get("patch") or {}
            if "favourite" in payload:
                item["favourite"] = payload["favourite"]
        out.append(item)
    return out


def outbox_cancel(row_id):
    """Drop one queued change: AniList never hears of it. The local change
    (watch marks, the curation overlay) stays as it is. True when a row went."""
    with _flush_lock, database.db() as c:
        return c.execute("DELETE FROM outbox WHERE id=?", (row_id,)).rowcount > 0


def outbox_retry_now():
    """Make every held row due now (TODO 14: the user asked the sync chip
    to try)."""
    with database.db() as c:
        c.execute("UPDATE outbox SET next_try=0")
    outbox_wake()


def outbox_retry_transient():
    """Make transiently failed rows due now (back from an outage) without
    bypassing backoff for rows AniList/MAL explicitly rejected."""
    with database.db() as c:
        c.execute("UPDATE outbox SET next_try=0 WHERE attempts>0 AND last_error LIKE 'transient:%'")
    outbox_wake()



def outbox_flush(limit=20):
    """One pass at a time: the loop and the sync chip's "try now" must never
    send the same row twice."""
    if not _flush_lock.acquire(blocking=False):
        return 0
    try:
        return _outbox_flush(limit)
    finally:
        _flush_lock.release()


def _save_error(res):
    """Extract a real error from an anilist_entry_save / anilist_favourite_set
    return dict, ignoring the intentional MAL-no-favourites answer."""
    if not isinstance(res, dict) or not res.get("error"):
        return None
    msg = str(res["error"])
    if msg.startswith("MyAnimeList can't change favourites"):
        return None
    return msg


def _outbox_flush(limit):
    """Send due rows FIFO through the normal write path. Auth failure stops
    the whole pass WITHOUT consuming attempts — the queue goes dormant until
    a valid token exists again (Decision 24). A transient failure ends the
    pass too: AniList is down for the rows behind it as well."""
    try:
        state = anilist.auth_status()
    except Exception:
        return 0
    if not state.get("connected"):
        return 0
    now = time.time()
    sent = 0
    sent_active = 0
    handled = 0
    cursor = 0
    start_service = anilist.service()
    account = anilist.account_id()
    remote = None  # the live list, fetched once for the pass's verify rows
    stop_active = False

    def active_unchanged():
        if anilist.service() != start_service:
            return False
        if account is not None and str(anilist.account_id()) != str(account):
            return False
        return True

    while handled < limit:
        with database.db() as c:
            due = c.execute("SELECT id, media_id, payload, attempts FROM outbox"
                            " WHERE next_try <= ? AND id > ? ORDER BY id LIMIT ?",
                            (now, cursor, limit)).fetchall()
        if not due:
            break
        for row_id, media_id, payload_s, attempts in due:
            cursor = row_id
            if handled >= limit:
                break
            try:
                payload = json.loads(payload_s)
            except ValueError as e:
                outbox_fail(row_id, attempts, "corrupt payload: %s" % e)
                handled += 1
                continue
            # Decision 24's hard line, mid-flush edition: a row created under a
            # different account is skipped (held) — auth_finish discards it with
            # a warning at connect time; it is never sent across accounts.
            # Skipped rows don't count toward `limit` so they cannot starve active rows.
            if payload.get("account_id") is not None and \
                    str(payload["account_id"]) != str(account):
                other = _paused_for(payload)
                if other:
                    sent += _flush_paused(row_id, media_id, payload_s, payload, attempts, other)
                    handled += 1
                continue
            if stop_active:
                continue
            if not active_unchanged():
                stop_active = True
                continue
            if "resync" in payload:
                with database.db() as c:
                    if not c.execute("SELECT 1 FROM outbox WHERE id=? AND payload=?",
                                     (row_id, payload_s)).fetchone():
                        continue
                handled += 1
                try:
                    settled = progress.replay_deferred(payload)
                except Exception as e:
                    outbox_fail(row_id, attempts, e, transient=True)
                    continue
                if not settled:
                    outbox_fail(row_id, attempts, "seasons not mapped yet", transient=True)
                    continue
                _delete_sent(row_id, payload_s)
                continue
            with media_save_lock(media_id):
                with database.db() as c:
                    if not c.execute("SELECT 1 FROM outbox WHERE id=? AND payload=?",
                                     (row_id, payload_s)).fetchone():
                        continue
                handled += 1
                if payload.get("verify"):
                    if remote is None:
                        try:
                            raw = anilist._cache_raw() if hasattr(anilist, "_cache_raw") else None
                            cached = anilist.anilist_cache_read()
                            # Re-read when the cache is older than 60 s so a 15-min
                            # stale snapshot can't lower progress raised elsewhere (S2-sync-5).
                            stale_ts = raw.get("_ts") if isinstance(raw, dict) else None
                            if cached and (stale_ts is None or time.time() - stale_ts <= 60):
                                data = cached
                            else:
                                data = anilist.anilist_user_data(max_age=60)
                        except Exception as e:
                            outbox_fail(row_id, attempts, "list unreachable: %s" % e, transient=True)
                            stop_active = True
                            continue
                        remote = {e["id"]: e for e in data.get("entries", [])}
                    payload["patch"] = outbox_verify(payload, remote.get(media_id))
                    if payload["patch"] is None:
                        _delete_sent(row_id, payload_s)
                        continue
                if not active_unchanged():
                    stop_active = True
                    continue
                try:
                    err = None
                    if payload.get("patch"):
                        err = _save_error(anilist.anilist_entry_save(media_id, payload["patch"]))
                    if not err and "favourite" in payload:
                        err = _save_error(anilist.anilist_favourite_set(media_id, payload["favourite"]))
                except anilist.AniListTransientError as e:
                    outbox_fail(row_id, attempts, e, transient=True)
                    stop_active = True
                    continue
                except anilist.AniListAuthError:
                    # Dormant (Decision 24): stop active rows, keep attempts untouched,
                    # retry when a valid token exists again.
                    stop_active = True
                    continue
                except ValueError as e:
                    outbox_fail(row_id, attempts, e)
                    continue
                if err:
                    outbox_fail(row_id, attempts, err)
                    continue
                _delete_sent(row_id, payload_s)
                sent += 1
                sent_active += 1
        if len(due) < limit:
            break
    if sent_active:
        anilist.bump_lists_stamp()
    return sent


def _is_mal(account_id):
    return str(account_id).startswith("mal:")


def _paused_for(payload):
    """The paused service a row can still go to (Decision 83): a plain
    edit (the entry editor's own pick, or one queued before a switch) for
    that service's current login. Watch tracking that still needs the
    lists — folder marks, unverified guesses — waits until it's in use."""
    acc = payload.get("account_id")
    which = "mal" if _is_mal(acc) else "anilist"
    if "resync" in payload or payload.get("verify") or which == anilist.service():
        return None
    return which if str(anilist.account_id(which)) == str(acc) else None


def _flush_paused(row_id, media_id, payload_s, payload, attempts, which):
    """Send one row to the paused service. Its trouble is its own: a
    failure backs this row off without stopping the in-use service's rows."""
    with media_save_lock(media_id):
        with database.db() as c:
            if not c.execute("SELECT 1 FROM outbox WHERE id=? AND payload=?",
                             (row_id, payload_s)).fetchone():
                return 0
        try:
            with anilist.using(which):
                # Re-verify inside using(which) in case the paused service disconnected mid-flush.
                if anilist.service() != which or str(anilist.account_id()) != str(payload.get("account_id")):
                    return 0
                err = None
                if payload.get("patch"):
                    err = _save_error(anilist.anilist_entry_save(media_id, payload["patch"]))
                if not err and "favourite" in payload:
                    err = _save_error(anilist.anilist_favourite_set(media_id, payload["favourite"]))
        except anilist.AniListTransientError as e:
            outbox_fail(row_id, attempts, e, transient=True)
            return 0
        except anilist.AniListAuthError:
            return 0  # dormant until that login works again (Decision 24)
        except ValueError as e:
            outbox_fail(row_id, attempts, e)
            return 0
        if err:
            outbox_fail(row_id, attempts, err)
            return 0
        _delete_sent(row_id, payload_s)
        return 1


def outbox_discard_other_accounts(new_account_id):
    """Decision 24: connecting a DIFFERENT account discards the held queue
    with a count (never send account A's activity to account B). Rows with
    no recorded account (defensive — unreachable via the routes) are kept
    and flushed under whoever connects. Decision 75: only the same
    service's rows — a paused AniList (or MAL) login keeps its own."""
    with database.db() as c:
        rows = c.execute("SELECT id, account_id FROM outbox WHERE account_id IS NOT NULL").fetchall()
        drop = [rid for rid, acc in rows
                if _is_mal(acc) == _is_mal(new_account_id) and str(acc) != str(new_account_id)]
        for rid in drop:
            c.execute("DELETE FROM outbox WHERE id=?", (rid,))
    return len(drop)


def outbox_loop():
    """Background flush: shortly after boot, then whenever new work is
    queued or every minute for retries. Failures are invisible here by
    design — the chip carries the state (Decision 3)."""
    _outbox_wake.wait(10)
    seen = _last_ok()
    while True:
        _outbox_wake.clear()
        try:
            seen = outbox_tick(seen)
        except Exception as e:
            util.log("outbox loop: %s" % e)
        _outbox_wake.wait(60)


def _last_ok():
    """When AniList or MyAnimeList last answered (Decision 75)."""
    return max(anilist.last_ok, anilist.mal.last_ok)


def outbox_tick(seen):
    """One loop pass. `seen` is when AniList last answered as of the previous
    pass; returns the new value."""
    if outbox_count():
        if _last_ok() > seen:
            # AniList answered something since the last pass (the list
            # refresh probes it every 5 min): back from an outage — retry
            # transiently failed rows now instead of waiting out the backoff
            # (TODO 14), while keeping backoff for rejected rows.
            outbox_retry_transient()
        outbox_flush()
    return _last_ok()


def anilist_refresh_loop():
    """Background freshness for the spine (TODO 8/17): the AniList cache used
    to refresh only when a UI visit hit /api/anilist, so on a long session
    without that tab the spine went stale and the library silently fell back
    to local mode. Every 5 minutes the non-forced fetch runs — it round-trips
    only when the cache is older than 10 minutes, so this costs at most one
    GraphQL call per ~10 minutes, and none at all in no-AniList mode."""
    time.sleep(30)
    while True:
        try:
            if anilist.anilist_connected() and anilist.account_name():
                anilist.anilist_user_data()
        except Exception as e:
            util.log("anilist refresh loop: %s" % e)
        time.sleep(300)



# --- Connect-time reconciliation (TODO 16, Decision 14) ---------------------
# When an account is (re)linked, two worlds meet: the local watch state and
# the AniList lists. Decision 14 splits the merge:
#   Facts (watched episodes): automatic, always the higher of the two — not
#     a user choice; the dialog informs.
#   Curation (status, score): the user decides per show, with bulk buttons.
# The pending marker (settings.reconcile_pending = viewer id) is set by
# auth_finish and cleared by apply/dismiss — so the dialog appears once per
# connect event, never on every boot.

RECONCILE_KEY = "reconcile_pending"


def reconcile_mark_pending(viewer_id):
    if viewer_id is not None:
        settings.set_setting(RECONCILE_KEY, str(viewer_id))


def reconcile_clear(seed=False):
    if seed:
        try:
            seed_catch_up_seen()
        except Exception as e:
            util.log("catch-up seed failed: %s" % e)
    with database.db() as c:
        c.execute("DELETE FROM settings WHERE key=?", (RECONCILE_KEY,))


# --- Auto-catch-up from AniList / MyAnimeList (Decision 121) ----------------
# Tracks the highest remote progress already seen per (service, account, media)
# so automatic catch-up marks newly finished episodes without undoing a user's
# intentional local unwatch (Decision 18.3) or a connect-dialog "Don't mark".

CATCH_UP_SEEN_KEY = "catch_up_seen"
_catch_up_lock = threading.Lock()


def _seen_encode(is_repeat, prog):
    return f"r:{int(prog)}" if is_repeat else int(prog)


def _seen_parse(raw):
    if isinstance(raw, int) and not isinstance(raw, bool):
        return False, raw
    if isinstance(raw, str) and raw.startswith("r:"):
        try:
            return True, int(raw[2:])
        except ValueError:
            return None, None
    return None, None


def _catch_up_acct_key():
    which = anilist.service()
    acc = anilist.account_id(which) if which else None
    if not which or acc is None:
        return None
    return f"{which}:{acc}"


def _load_seen():
    raw = settings.get_setting(CATCH_UP_SEEN_KEY)
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except ValueError:
        return {}


def note_catch_up_seen(media_id, status, progress_n, which=None, acc=None):
    """Record progress this device itself just saved to AniList / MAL so the
    next list read doesn't treat our own push as 'watched elsewhere' and
    re-tick an intentional local unwatch (S2-sync-1)."""
    if media_id is None or progress_n is None:
        return
    with _catch_up_lock:
        which = which or anilist.service()
        acc = acc if acc is not None else (anilist.account_id(which) if which else None)
        if not which or acc is None:
            return
        acct_key = f"{which}:{acc}"
        all_seen = _load_seen()
        seen = dict(all_seen.get(acct_key) or {})
        k = str(int(media_id))
        tok = _seen_encode(status == "REPEATING", int(progress_n))
        if seen.get(k) != tok:
            seen[k] = tok
            all_seen[acct_key] = seen
            settings.set_setting(CATCH_UP_SEEN_KEY, json.dumps(all_seen))


def seed_catch_up_seen(data=None):
    """Record current remote progress for all trackable entries without
    marking episodes watched — called when the connect-time reconcile dialog
    closes so declining historical marks is respected while future episodes
    watched on another device still catch up automatically."""
    with _catch_up_lock:
        acct_key = _catch_up_acct_key()
        if not acct_key:
            return
        data = data if data is not None else anilist.anilist_cache_stale()
        entries = (data or {}).get("entries") or []
        if not entries:
            return
        remote = {e["id"]: e for e in entries if isinstance(e, dict) and e.get("id")}
        all_seen = _load_seen()
        seen = dict(all_seen.get(acct_key) or {})
        dirty = False
        for _, u, e in _listed_units(remote):
            if not u["eps"]:
                continue
            k = str(u["media_id"])
            tok = _seen_encode(e.get("status") == "REPEATING", int(e.get("progress") or 0))
            if seen.get(k) != tok:
                seen[k] = tok
                dirty = True
        if dirty:
            all_seen[acct_key] = seen
            settings.set_setting(CATCH_UP_SEEN_KEY, json.dumps(all_seen))


def auto_catch_up(data=None):
    """Mark local episodes watched when AniList / MyAnimeList progress is
    ahead of what this device last saw (Decision 121). Never runs while the
    connect-time reconcile dialog is pending, never pushes back to the remote
    service, and never clobbers an intentional local unwatch."""
    if not settings.automation_enabled("auto_catch_up") or _reconcile_pending():
        return 0
    with _catch_up_lock:
        acct_key = _catch_up_acct_key()
        if not acct_key:
            return 0
        if data is not None and (data.get("service") == "mal") != acct_key.startswith("mal:"):
            return 0  # the other service's lists, read before a "Lists from" switch
        data = data if data is not None else anilist.anilist_cache_stale()
        entries = (data or {}).get("entries") or []
        if not entries:
            return 0
        remote = {e["id"]: e for e in entries if isinstance(e, dict) and e.get("id")}
        all_seen = _load_seen()
        first_run = acct_key not in all_seen
        seen = dict(all_seen.get(acct_key) or {})
        dirty = False
        ep_ids = []
        rw_clear_ids = []
        marked = 0
        if first_run:
            # D1-delta-1: first catch-up for an account with no baseline yet
            # only records current remote progress and marks nothing, so old
            # marks declined at connect (Decision 48) are never re-ticked.
            for _, u, e in _listed_units(remote):
                if not u["eps"]:
                    continue
                seen[str(u["media_id"])] = _seen_encode(
                    e.get("status") == "REPEATING", int(e.get("progress") or 0),
                )
            all_seen[acct_key] = seen
            settings.set_setting(CATCH_UP_SEEN_KEY, json.dumps(all_seen))
            return 0
        for _, u, e in _listed_units(remote):
            if not u["eps"]:
                continue
            mid = u["media_id"]
            k = str(mid)
            done = int(e.get("progress") or 0)
            is_rep = e.get("status") == "REPEATING"
            prev_raw = seen.get(k)
            prev_rep, prev_prog = _seen_parse(prev_raw) if prev_raw is not None else (None, None)
            ref = f"aid:{mid}"
            rw = progress.rewatch_get(ref)
            if rw:
                if is_rep and done > 0:
                    base = prev_prog if prev_rep else 0
                    if done > base:
                        slots = _slots(u)
                        already = set(rw.get("done") or ())
                        nums = [n for n in sorted(slots) if base < n <= done and n not in already]
                        if nums:
                            progress.rewatch_mark(ref, nums, True)
                            for n in nums:
                                rw_clear_ids.extend(ep["id"] for ep in slots[n])
                            marked += len(nums)
                    tok = _seen_encode(True, done)
                    if seen.get(k) != tok:
                        seen[k] = tok
                        dirty = True
                elif e.get("status") == "COMPLETED" and prev_rep:
                    # Rewatch finished on another client (REPEATING -> COMPLETED):
                    # close the local run so the next play won't flip it back (S2-sync-4).
                    progress.rewatch_end(ref)
                    marked += 1
                    tok = _seen_encode(False, done)
                    if seen.get(k) != tok:
                        seen[k] = tok
                        dirty = True
                continue
            if prev_prog is None:
                base = 0
            elif is_rep != prev_rep:
                base = 0 if is_rep else prev_prog
            else:
                base = prev_prog
            if done > base:
                behind = _behind_anilist(u, e)
                picked = {n: ids for n, ids in behind.items() if prev_prog is None or n > base}
                for ids in picked.values():
                    ep_ids.extend(ids)
                marked += len(picked)
            tok = _seen_encode(is_rep, done)
            if seen.get(k) != tok:
                seen[k] = tok
                dirty = True
        if ep_ids or rw_clear_ids:
            with database.db() as c:
                if ep_ids:
                    c.executemany(
                        "INSERT INTO episodes(id,watched) VALUES(?,1)"
                        " ON CONFLICT(id) DO UPDATE SET watched=1, position=0",
                        [(ep_id,) for ep_id in ep_ids],
                    )
                if rw_clear_ids:
                    c.executemany("UPDATE episodes SET position=0 WHERE id=?",
                                  [(ep_id,) for ep_id in rw_clear_ids])
        if dirty:
            all_seen[acct_key] = seen
            settings.set_setting(CATCH_UP_SEEN_KEY, json.dumps(all_seen))
        if marked:
            from . import peersync
            peersync.changed()
        return marked


def _reconcile_pending():
    account = anilist.account_id()
    return account is not None and settings.get_setting(RECONCILE_KEY) == str(account)


def _listed_units(remote):
    """(show, unit, list entry) once per entry on the user's lists. The
    connect-time reconcile runs on the merged library: an entry's files
    and its online episodes (ani-cli's linked list) are one unit, as on
    the show page (TODO 191): its linked list, else its aired episodes. `fits` says whether every source fits the
    entry (unit_fits); a source that doesn't brings no episodes, so a
    wrong match never pushes or marks anything — its show still takes
    part in the curation check. The show is the folder when there is one."""
    scan = library.scan_library()
    library.merge_db(scan)  # the folder's match, season map and watch facts live in hub.db
    links = streaming.stream_links_all()
    merged = {}
    for s in scan + streaming.stream_shows(scan, links) + _unlinked_online(remote, links):
        for u in mapping.release_units(streaming.trackable(s)):
            e = remote.get(u["media_id"])
            if e is None:
                continue
            fits = mapping.unit_fits(u, e.get("episodes"))
            have = merged.setdefault(u["media_id"], (s, {"media_id": u["media_id"], "eps": [], "fits": True}))[1]
            if fits:
                have["eps"] += u["eps"]
            else:
                have["fits"] = False
    for mid, (s, u) in merged.items():
        yield s, u, remote[mid]


def _aired(e):
    """How many episodes of a list entry are out (streaming.release_aired
    for a list row)."""
    nxt = (e.get("next_episode") or {}).get("number")
    if e.get("airing") == "NOT_YET_RELEASED":
        return 0
    if e.get("airing") == "RELEASING" and nxt:
        return streaming.next_aired(nxt, e["next_episode"].get("at"))
    return e.get("episodes") or 0


def _unlinked_online(remote, links):
    """Entries ani-cli hasn't linked yet still have their aired episodes
    online, as on the show page ("stream:<id>:<n>" plays and links on the
    way): one online show each, while ani-cli is there and hasn't come up
    empty for the entry."""
    if not anicli.anicli_path():
        return []
    linked, missed, rows = {l["media_id"] for l in links}, streaming.stream_missed_ids(), streaming._stream_rows()
    out = []
    for mid, e in remote.items():
        if mid in linked or mid in missed or not _aired(e):
            continue
        eps = [{"id": f"stream:{mid}:{n}", "number": n, "watched": bool((rows.get(f"stream:{mid}:{n}") or (0,))[0])}
               for n in range(1, _aired(e) + 1)]
        out.append({"id": f"aid:{mid}", "title": e.get("title"), "seasons": [{"episodes": eps, "releases": [
            {"id": mid, "first_ep": 1, "last_ep": None, "offset": 0, "total": e.get("episodes")}]}]})
    return out


def _slots(u):
    """The entry's own episode numbers → that number's sources (file and/or
    online); a number is watched when any of its sources is."""
    by_n = {}
    for ep, n in u["eps"]:
        by_n.setdefault(n, []).append(ep)
    return by_n


def _behind_anilist(u, e):
    """Episode numbers AniList counts as seen and this PC doesn't, with the
    ids of every source of each (file and online), when AniList is ahead of
    the highest episode watched here: {number: [ids]}."""
    done = e.get("progress") or 0
    slots = _slots(u)
    seen = {n for n, eps in slots.items() if any(ep["watched"] for ep in eps)}
    if any(n >= done for n in seen):
        return {}
    return {n: [ep["id"] for ep in eps] for n, eps in sorted(slots.items()) if n not in seen and n <= done}


def reconcile_analyze():
    """Compute the connect-time merge. Progress this device is ahead on
    goes to AniList at once (guarded); episodes AniList is ahead on come
    back as `marks`, for the user to accept (Decision 48), and curation
    conflicts as rows. Only shows whose matched release is ALSO on the
    user's lists participate — pushing facts to an unlisted show would
    create list entries, which is the
    consent-gated auto-track domain (Decision 5, TODO 15). Per entry
    (release_units): each mapped season of a folder reconciles against its
    own entry; unmapped seasons sit out."""
    if not _reconcile_pending():
        return {"pending": False, "facts": [], "conflicts": [], "marks": []}
    try:
        data = anilist.anilist_user_data(force=True)
    except Exception as e:
        return {"pending": True, "facts": [], "conflicts": [], "marks": [],
                "error": anilist.friendly_error(e)}
    remote = {e["id"]: e for e in data.get("entries", [])}
    fmt = data.get("score_format") or "POINT_10"
    facts, conflicts, marks = [], [], []
    for s, u, e in _listed_units(remote):
        aid = u["media_id"]
        label = e.get("title") or s["title"]
        # Facts, per entry, in the entry's own numbering; a source that
        # doesn't fit the entry is never pushed (unit_fits, in
        # _listed_units). An unknown total (airing) can't rule it out.
        if u["eps"]:
            watched = [n for ep, n in u["eps"] if ep["watched"]]
            local_highest = max(watched) if watched else 0
            if e.get("status") == "REPEATING":
                # Decision 107: on a rewatch, remote progress is the rewatch
                # run's position — never push the first run's max(watched) over it.
                rw = progress.rewatch_get("aid:%d" % aid)
                rw_done = [n for n in (rw["done"] if rw else []) if isinstance(n, int)]
                local_highest = max(rw_done) if rw_done else 0
            remote_progress = e.get("progress") or 0
            if local_highest > remote_progress:
                if not outbox_pending_for(aid):
                    outbox_enqueue(aid, patch={"progress": local_highest})
                facts.append({"show": label, "kind": "progress",
                              "remote": remote_progress, "local": local_highest,
                              "media_id": aid, "show_id": s["id"]})
            behind = _behind_anilist(u, e)
            if behind:
                # The dialog draws each show's real episodes (additive):
                # `numbers` get marked (a file or online), `watched` already
                # are; anything else up to `remote` is neither here nor online.
                marks.append({"show": label, "media_id": aid, "remote": remote_progress,
                              "episodes": len(behind), "show_id": s["id"],
                              "total": e.get("episodes"), "numbers": sorted(behind),
                              "watched": sorted(set(watched))})
        # Curation (user decides): only when the local overlay holds an
        # opinion — a never-touched show has no local values to defend.
        cur = library.curation_get("aid:%d" % aid) or {}
        r_status, l_status = e.get("status"), cur.get("status")
        # score100 is already on the 0-100 scale; `score` is POINT_10
        # (old caches carry only that one).
        r_score = (float(e["score100"]) if e.get("score100") is not None
                   else anilist._score_norm(e.get("score"), "POINT_10"))
        l_fmt = (cur.get("prefs") or {}).get("score_format") or fmt
        l_score = anilist._score_norm(cur.get("score"), l_fmt)
        l_shown = (anilist.score_from100(l_score, fmt) if l_fmt != fmt and l_score is not None
                   else cur.get("score"))
        status_diff = l_status and r_status and l_status != r_status
        score_diff = (l_score is not None and r_score is not None
                      and anilist.score_from100(l_score, fmt) != anilist.score_from100(r_score, fmt))
        if status_diff or score_diff:
            conflicts.append({
                "media_id": aid, "show_id": s["id"], "title": label,
                "remote": {"status": r_status, "score": _user_score(e, fmt)},
                "local": {"status": l_status, "score": l_shown},
                "diff": ("status" if status_diff else "") +
                        ("+score" if status_diff and score_diff else
                         ("score" if score_diff else "")),
            })
    return {"pending": True, "facts": facts, "conflicts": conflicts, "marks": marks}


def reconcile_mark_watched():
    """The user's yes to `marks` (Decision 48): episodes up to AniList's
    progress become watched here, files and online episodes alike. Returns
    how many episode numbers were marked."""
    if not _reconcile_pending():
        return 0
    remote = {e["id"]: e for e in anilist.anilist_user_data().get("entries", [])}
    marked = 0
    ep_ids = []
    for _, u, e in _listed_units(remote):
        for ids in _behind_anilist(u, e).values():
            ep_ids.extend(ids)  # the file and the online episode alike
            marked += 1
    if ep_ids:
        with database.db() as c:
            c.executemany(
                "INSERT INTO episodes(id,watched) VALUES(?,1)"
                " ON CONFLICT(id) DO UPDATE SET watched=1, position=0",
                [(ep_id,) for ep_id in ep_ids],
            )
    return marked


def _user_score(e, fmt):
    """A cached list entry's score in the user's own format — the scale the
    local overlay keeps (the list's `score` is always POINT_10)."""
    s = anilist.score_from100(e.get("score100"), fmt)
    return e.get("score") if s is None else s


def outbox_pending_for(media_id):
    """Queued rows for this entry on the account being read (the one in
    use, or the editor's pick — Decision 83)."""
    account = anilist.account_id()
    with database.db() as c:
        rows = c.execute("SELECT account_id FROM outbox WHERE media_id=?", (media_id,)).fetchall()
    return sum(1 for (acc,) in rows if acc is None or str(acc) == str(account))


def outbox_raise_progress(media_id, progress, rewatch=False):
    """Raise the newest queued row's progress when it is a plain
    progress-only intent (the auto-track/bulk shape) below `progress`.
    Rows carrying anything else (or a different rewatch mode) are left alone.
    Returns True when a row was raised."""
    account = anilist.account_id()
    want_rw = bool(rewatch)
    with database.db() as c:
        row = next((r for r in c.execute("SELECT id, payload, account_id FROM outbox WHERE media_id=?"
                                         " ORDER BY id DESC", (media_id,)).fetchall()
                    if r[2] is None or str(r[2]) == str(account)), None)
        if not row:
            return False
        try:
            payload = json.loads(row[1])
        except ValueError:
            return False
        patch = payload.get("patch") or {}
        row_rw = bool((payload.get("verify") or {}).get("rewatch")) if isinstance(payload.get("verify"), dict) else False
        if row_rw != want_rw or set(patch) != {"progress"} or "favourite" in payload \
                or not isinstance(patch["progress"], int) or patch["progress"] >= progress:
            return False
        payload["patch"] = {"progress": progress}
        return c.execute("UPDATE outbox SET payload=? WHERE id=? AND payload=?",
                         (json.dumps(payload), row[0], row[1])).rowcount == 1


def outbox_trim_saved(media_id, fields, account, progress=None):
    """A direct save of `fields` (patch keys, and "favourite") just went
    through for this entry and account: queued rows would only send older
    values over it later. Those fields leave them, a plain progress row at
    or below the saved `progress` goes, and rows left empty go. Guarded like
    the flush: a row that changed meanwhile is left as it is. Never raises
    (the save itself succeeded). Returns how many rows changed."""
    fields, changed = set(fields), 0
    try:
        with database.db() as c:
            rows = c.execute("SELECT id, payload, account_id FROM outbox WHERE media_id=?",
                             (media_id,)).fetchall()
        for row_id, payload_s, acc in rows:
            if acc is not None and str(acc) != str(account):
                continue
            try:
                payload = json.loads(payload_s)
            except ValueError:
                continue
            if not isinstance(payload, dict) or "resync" in payload:
                continue
            patch = {k: v for k, v in (payload.get("patch") or {}).items() if k not in fields}
            if set(patch) == {"progress"} and isinstance(progress, int) \
                    and isinstance(patch["progress"], int) and patch["progress"] <= progress:
                patch = {}
            new = dict(payload, patch=patch)
            if "favourite" in fields:
                new.pop("favourite", None)
            if new == payload:
                continue
            with database.db() as c:
                if not patch and "favourite" not in new:
                    n = c.execute("DELETE FROM outbox WHERE id=? AND payload=?", (row_id, payload_s)).rowcount
                else:
                    n = c.execute("UPDATE outbox SET payload=? WHERE id=? AND payload=?",
                                  (json.dumps(new), row_id, payload_s)).rowcount
            changed += n
    except Exception as e:
        util.log("outbox: queued rows for %s not trimmed: %s" % (media_id, e))
    return changed


def outbox_drop_media(media_id, account):
    """The entry was taken off this account's list: what still waits for it
    there would only put it back."""
    with database.db() as c:
        rows = c.execute("SELECT id, account_id FROM outbox WHERE media_id=?", (media_id,)).fetchall()
        gone = [(i,) for i, acc in rows if acc is None or str(acc) == str(account)]
        c.executemany("DELETE FROM outbox WHERE id=?", gone)
    return len(gone)


def outbox_queue_progress(media_id, progress, verify=None):
    """Watched up to `progress` while rows for the entry wait: raise the
    newest plain progress row, else queue the progress as its own row
    (behind the user's own edit, which stays as it is) — unless a waiting
    row already sends this much. True when queued or raised."""
    want_rw = bool((verify or {}).get("rewatch")) if isinstance(verify, dict) else False
    if outbox_raise_progress(media_id, progress, rewatch=want_rw):
        return True
    account = anilist.account_id()
    with database.db() as c:
        rows = c.execute("SELECT payload, account_id FROM outbox WHERE media_id=?", (media_id,)).fetchall()
    for payload_s, acc in rows:
        if acc is not None and str(acc) != str(account):
            continue
        try:
            pl = json.loads(payload_s)
            sent = (pl.get("patch") or {}).get("progress")
            row_rw = bool((pl.get("verify") or {}).get("rewatch")) if isinstance(pl.get("verify"), dict) else False
        except (ValueError, AttributeError):
            continue
        if row_rw == want_rw and isinstance(sent, int) and sent >= progress:
            return False
    outbox_enqueue(media_id, patch={"progress": progress}, verify=verify)
    return True


def reconcile_apply(decisions):
    """Apply the user's curation choices. 'anilist' adopts the remote values
    into the local overlay (no write needed — already there); 'local' keeps
    the overlay and pushes its values to AniList through the outbox (rate
    -limit friendly, and it survives a post-connect connection drop)."""
    applied = 0
    remote_known, fmt = {}, "POINT_10"
    try:
        data = anilist.anilist_user_data()
        remote_known = {e["id"]: e for e in data.get("entries", [])}
        fmt = data.get("score_format") or fmt
    except Exception as e:
        util.log("your list can't be read while comparing, so its values weren't taken over: %r" % e)
    for d in decisions or []:
        try:
            media_id = int(d.get("media_id"))
        except (TypeError, ValueError):
            continue
        winner = d.get("winner")
        ref = "aid:%d" % media_id
        if winner == "anilist":
            e = remote_known.get(media_id) or {}
            cpatch = {}
            if e.get("status"):
                cpatch["status"] = e["status"]
            if e.get("score") is not None:
                cpatch["score"] = _user_score(e, fmt)
                cur_prefs = dict((library.curation_get(ref) or {}).get("prefs") or {})
                cur_prefs["score_format"] = fmt
                cpatch["prefs"] = cur_prefs
            if cpatch:
                library.curation_set(ref, cpatch)
                applied += 1
        elif winner == "local":
            cur = library.curation_get(ref) or {}
            patch = {}
            if cur.get("status"):
                patch["status"] = cur["status"]
            if cur.get("score") is not None:
                l_fmt = (cur.get("prefs") or {}).get("score_format") or fmt
                if l_fmt != fmt:
                    norm = anilist._score_norm(cur["score"], l_fmt)
                    converted = anilist.score_from100(norm, fmt) if norm is not None else None
                    patch["score"] = converted if converted is not None else cur["score"]
                else:
                    patch["score"] = cur["score"]
            if patch:
                outbox_enqueue(media_id, patch=patch)
                applied += 1
    reconcile_clear(seed=True)
    return applied
