"""Watch progress: completion events, AniList tracking, watched marks, rewatch runs."""

import json
import re
import threading

from . import anilist, database, franchise, library, mapping, settings, streaming, sync, util


REWATCH_REF_RE = re.compile(r"^(aid:[1-9][0-9]{0,9}|sid:[A-Za-z0-9_-]{1,64})$")


def _norm_done(ref, items):
    """Normalize a rewatch's done list: sorted unique numbers for aid:, strings for sid:."""
    out = []
    seen = set()
    if ref.startswith("aid:"):
        for x in items or ():
            if isinstance(x, bool) or not isinstance(x, (int, float)):
                continue
            v = int(x) if float(x).is_integer() else float(x)
            if v >= 0 and v not in seen:
                seen.add(v)
                out.append(v)
        out.sort()
    else:
        for x in items or ():
            if isinstance(x, str) and x and x not in seen:
                seen.add(x)
                out.append(x)
        out.sort()
    return out


def rewatches_all():
    """Active rewatch runs: {ref: {started_at, done, updated_at}}."""
    with database.db() as c:
        rows = c.execute("SELECT ref, started_at, done, updated_at FROM rewatches"
                         " WHERE started_at IS NOT NULL").fetchall()
    out = {}
    for ref, started_at, done_s, updated_at in rows:
        try:
            done = json.loads(done_s) if done_s else []
        except ValueError:
            done = []
        out[ref] = {"started_at": started_at, "done": _norm_done(ref, done), "updated_at": updated_at}
    return out


def rewatch_get(ref):
    """Active rewatch for `ref`, or None."""
    if not ref:
        return None
    with database.db() as c:
        row = c.execute("SELECT started_at, done, updated_at FROM rewatches"
                        " WHERE ref=? AND started_at IS NOT NULL", (ref,)).fetchone()
    if not row:
        return None
    try:
        done = json.loads(row[1]) if row[1] else []
    except ValueError:
        done = []
    return {"started_at": row[0], "done": _norm_done(ref, done), "updated_at": row[2]}


def rewatch_start(ref, restore=None):
    """Begin a rewatch run for `ref` (or restore a previously ended run on Undo)."""
    now = util.utc_stamp()
    if isinstance(restore, dict) and isinstance(restore.get("started_at"), str) and restore["started_at"]:
        started_at = restore["started_at"]
        done = _norm_done(ref, restore.get("done"))
    else:
        started_at = now
        done = []
    with database.db() as c:
        c.execute("""INSERT INTO rewatches(ref, started_at, done, updated_at) VALUES(?,?,?,?)
                     ON CONFLICT(ref) DO UPDATE SET started_at=excluded.started_at,
                     done=excluded.done, updated_at=excluded.updated_at""",
                  (ref, started_at, json.dumps(done), now))
    return {"started_at": started_at, "done": done, "updated_at": now}


def _ref_episode_ids(ref):
    """All episode ids (disk + online) belonging to a rewatch ref."""
    if ref.startswith("aid:"):
        mid = int(ref[4:])
        ids = []
        scan, streams = streaming.library_shows()
        for s in scan + streams:
            for u in mapping.release_units(streaming.trackable(s)):
                if u["media_id"] == mid:
                    ids.extend(ep["id"] for ep, _ in u["eps"])
        with database.db() as c:
            ids.extend(r[0] for r in c.execute("SELECT id FROM episodes WHERE id LIKE ?", (f"stream:{mid}:%",)))
        return list(dict.fromkeys(ids))
    if ref.startswith("sid:"):
        s = library.media_by_id(ref[4:])
        return [ep["id"] for sea in s["seasons"] for ep in sea["episodes"]] if s else []
    return []


def rewatch_end(ref):
    """End an active rewatch run for `ref`, preserving all original watched facts
    and history while clearing any mid-rewatch pause position so the show leaves
    Continue watching cleanly. Returns the previous active state (for Undo), or None."""
    prev = rewatch_get(ref)
    if not prev:
        return None
    now = util.utc_stamp()
    ids = _ref_episode_ids(ref)
    with database.db() as c:
        c.execute("UPDATE rewatches SET started_at=NULL, done='[]', updated_at=? WHERE ref=?", (now, ref))
        if ids:
            marks = ",".join("?" for _ in ids)
            c.execute(f"UPDATE episodes SET position=0 WHERE id IN ({marks}) AND watched=1"
                      " AND duration>0 AND position/duration < 0.92", ids)
    return prev


def rewatch_mark(ref, items, watched=True):
    """Mark episode numbers (aid:) or ids (sid:) done/undone in an active rewatch."""
    cur = rewatch_get(ref)
    if not cur:
        return None
    norm = set(_norm_done(ref, items))
    done = set(cur["done"])
    if watched:
        done |= norm
    else:
        done -= norm
    new_done = _norm_done(ref, done)
    now = util.utc_stamp()
    with database.db() as c:
        c.execute("UPDATE rewatches SET done=?, updated_at=? WHERE ref=?",
                  (json.dumps(new_done), now, ref))
    return {"started_at": cur["started_at"], "done": new_done, "updated_at": now}


def rewatch_ref_for_episode(ep_id):
    """(ref, key) for an episode id: ("aid:<media_id>", number) when mapped to
    an AniList entry, else ("sid:<show_id>", ep_id) for an unmatched folder."""
    if isinstance(ep_id, str) and ep_id.startswith("stream:"):
        mid = streaming.stream_media_id(ep_id)
        parts = ep_id.split(":", 2)
        if mid and len(parts) == 3 and parts[2]:
            try:
                return f"aid:{mid}", streaming._stream_num(parts[2])
            except (IndexError, ValueError, TypeError):
                return None
        return None
    s, ep = library.episode_by_id(ep_id)
    if s and ep:
        unit, n = mapping.unit_of_episode(streaming.trackable(s), ep_id)
        if unit and n is not None:
            return f"aid:{unit['media_id']}", n
        if not s["id"].startswith("aid:"):
            return f"sid:{s['id']}", ep_id
    return None


def rewatch_start_for_episode(ep_id):
    """Start a rewatch run for whichever entry/folder owns `ep_id`."""
    info = rewatch_ref_for_episode(ep_id)
    if not info:
        return None
    return rewatch_start(info[0])


def rewatch_record_finish(ep_id):
    """Record a finished episode in its active rewatch run (before AniList sync).
    Returns (ref, key, rewatch_dict) when recorded, else None."""
    info = rewatch_ref_for_episode(ep_id)
    if not info:
        return None
    ref, key = info
    if not rewatch_get(ref):
        return None
    updated = rewatch_mark(ref, [key], watched=True)
    return (ref, key, updated) if updated else None


def rewatch_maybe_complete(ep_id):
    """After playback finishes and AniList syncs: if the active rewatch run for
    `ep_id` is now finished, end it — and for multi-season franchises where the
    next main-story season is already watched here, chain the rewatch onto it."""
    info = rewatch_ref_for_episode(ep_id)
    if not info:
        return False
    ref, key = info
    rw = rewatch_get(ref)
    if not rw:
        return False
    done = set(rw["done"])
    if ref.startswith("aid:"):
        from . import pages
        mid = int(ref[4:])
        page = pages.franchise_view(mid, background=False)
        entry = next((e for e in page["entries"] if e["id"] == mid), None)
        if not entry:
            return False
        playable = [x["number"] for x in entry["slots"]
                    if x.get("local") or (x.get("online") and entry["online"]["available"])]
        nums = playable or [x["number"] for x in entry["slots"]]
        if not nums:
            return False
        at_end = key == max(nums) and not (isinstance(key, int) and key < (entry.get("aired") or 0))
        if not (all(n in done for n in nums) or at_end):
            return False
        rewatch_end(ref)
        nxt_mid = franchise.story_next().get(mid)
        if nxt_mid and not rewatch_get(f"aid:{nxt_mid}"):
            nxt_e = next((e for e in page["entries"] if e["id"] == nxt_mid), None)
            if nxt_e and nxt_e["slots"]:
                have = any(x.get("local") for x in nxt_e["slots"]) or nxt_e["online"]["linked"]
                nxt_play = [x for x in nxt_e["slots"]
                            if x.get("local") or (x.get("online") and nxt_e["online"]["available"])]
                if have and nxt_play and all(x["watched"] for x in nxt_play):
                    rewatch_start(f"aid:{nxt_mid}")
        return True
    show_id = ref[4:]
    s = library.media_by_id(show_id)
    if not s:
        return False
    all_ids = [ep["id"] for sea in s["seasons"] for ep in sea["episodes"]]
    if not all_ids:
        return False
    if all(i in done for i in all_ids) or key == all_ids[-1]:
        rewatch_end(ref)
        return True
    return False


def _completion_event(media_id, title):
    """Record a show-completion event (TODO 9, Decision 25): one-shot popup
    keyed (media_id, completion count) — rewatches bump the count and are
    NEW events; dismissed ones never re-appear. The newest unseen event is
    served through /api/now."""
    with database.db() as c:
        row = c.execute("SELECT COALESCE(MAX(count),0) FROM completion_events"
                        " WHERE media_id=?", (media_id,)).fetchone()
        count = row[0] + 1
        c.execute("INSERT INTO completion_events(media_id,count,seen,ts,title)"
                  " VALUES(?,?,0,?,?)", (media_id, count, util.utc_stamp(), title))
    with _completion_lock:
        _load_pending()  # on the run's first event, this already reads the row just written
        if not any(e["media_id"] == media_id and e["count"] == count for e in _completion_pending):
            _completion_pending.append({"media_id": media_id, "count": count,
                                        "title": title})


def _load_pending():
    """Once per run (under _completion_lock): unseen events of the last week
    from the database, so a restart before the popup was answered doesn't
    lose it. Older ones stay quiet — a month-old popup is noise."""
    global _completion_loaded
    if _completion_loaded:
        return
    _completion_loaded = True
    with database.db() as c:
        rows = c.execute("SELECT media_id, count, title FROM completion_events WHERE seen=0"
                         " AND ts >= datetime('now','-7 days') ORDER BY ts").fetchall()
    known = {(e["media_id"], e["count"]) for e in _completion_pending}
    _completion_pending[:0] = [{"media_id": int(m), "count": n, "title": t} for m, n, t in rows
                               if (int(m), n) not in known]


def _pending_completion():
    with _completion_lock:
        _load_pending()
        return dict(_completion_pending[-1]) if _completion_pending else None


def completion_payload(event):
    """Add optional in-memory next-season playback data to a completion event
    for /api/now and /api/phone/progress (additive)."""
    if not event:
        return None
    out = dict(event)
    with _completion_lock:
        nxt = _completion_next.get((out["media_id"], out["count"]))
    if nxt:
        out["next"] = dict(nxt)
    return out


def pending_completion_payload():
    return completion_payload(_pending_completion())


def _dismiss_completion(media_id, count):
    with database.db() as c:
        c.execute("UPDATE completion_events SET seen=1 WHERE media_id=? AND count=?",
                  (media_id, count))
    with _completion_lock:
        _completion_pending[:] = [e for e in _completion_pending
                                  if not (e["media_id"] == media_id
                                          and e["count"] == count)]
        _completion_next.pop((media_id, count), None)


_completion_lock = threading.Lock()
_completion_pending = []
_completion_next = {}
_completion_loaded = False


def anilist_track_show(s, manual=False, only=None):
    """_track plus TODO 59: marks on seasons that can't be mapped to entries
    yet (the folder's franchise isn't built — AniList unreachable since the
    match) are deferred, not dropped (sync.outbox_defer). Returns _track's
    patches, {"later": True} when only a deferral was queued, or None."""
    deferred = False
    if anilist.anilist_connected() and (manual or settings.automation_enabled("auto_progress_sync")):
        deferred = _defer_unmapped(s, only, manual)
    return _track(s, manual, only) or ({"later": True} if deferred else None)


def _defer_unmapped(s, only, manual):
    """Queue the folder's watched episodes that no entry holds while its
    franchise isn't stored. Once it is, unmapped episodes are local by
    design (specials, seasons pinned to no entry) and nothing is deferred."""
    anchor = (s.get("meta") or {}).get("anilist_id")
    if not anchor or mapping.franchise_entries([anchor]).get(anchor):
        return False
    mapped = {ep["id"] for u in mapping.release_units(s) for ep, _ in u["eps"]}
    eps = [ep["id"] for sea in s["seasons"] for ep in sea["episodes"]
           if ep["watched"] and ep["id"] not in mapped and (only is None or ep["id"] in only)]
    if not eps:
        return False
    sync.outbox_defer(s["id"], eps, manual)
    return True


def replay_deferred(payload):
    """A deferred row's turn in the flush: True once settled (synced through
    the normal path, or the folder is gone), False while the franchise is
    still missing."""
    s = library.media_by_id(payload["resync"])
    if not s:
        return True
    anchor = (s.get("meta") or {}).get("anilist_id")
    if anchor and not mapping.franchise_entries([anchor]).get(anchor):
        return False
    _track(streaming.trackable(s), bool(payload.get("manual")), set(payload["eps"]))
    return True


def _track(s, manual=False, only=None):
    """Sync one local show against the cached AniList state — Decision 21's
    highest-watched progress plus Decision 5's consent-gated auto-add, per
    entry (release_units): each mapped season, or part of one, syncs to its
    own entry with the entry's own episode numbers; unmapped seasons stay
    local. All writes ride the outbox (TODO 14): offline/backoff/dedupe
    handled once. Compares against the cache only — never a synchronous
    read — and skips silently when it's cold; the next watched episode
    catches up. An entry's files may not exceed its total (unit_fits).
    manual=True (TODO 6 bulk marks): an explicit user click syncs even when
    the auto_progress_sync automation is off (Decision 27 — a button you
    pressed is you acting, not an automation); the auto-add consent toggle
    still gates unlisted entries. `only` (episode ids) limits the sync to
    the entries holding those episodes — playing S3E5 never touches S1's
    entry. Returns the enqueued patch (one entry), {media id: patch}
    (several), or None."""
    if not anilist.anilist_connected():
        return None
    add = settings.automation_enabled("auto_add_watch")
    if not manual and not settings.automation_enabled("auto_progress_sync") and not add:
        return None
    cached = anilist.anilist_cache_read()
    if not cached:
        if manual or settings.automation_enabled("auto_progress_sync"):
            return _track_blind(s, only, add)
        return None
    entries = {e.get("id"): e for e in cached.get("entries", [])}
    # Progress of listed entries is the Track episodes switch's alone: auto
    # -add being on must not publish progress the user switched off.
    track = manual or settings.automation_enabled("auto_progress_sync")
    active_rw = rewatches_all()
    patches = {}
    for u in mapping.release_units(s):
        if only is not None and not any(ep["id"] in only for ep, _ in u["eps"]):
            continue
        aid = u["media_id"]
        rw = active_rw.get(f"aid:{aid}")
        if rw is not None:
            rw_nums = [int(n) for n in rw["done"] if isinstance(n, (int, float)) and float(n).is_integer() and n >= 1]
            highest = max(rw_nums) if rw_nums else 0
        else:
            watched = [n for ep, n in u["eps"] if ep["watched"]]
            highest = max(watched) if watched else 0
        remote = entries.get(aid)
        if remote is not None:
            if not track or not mapping.unit_fits(u, remote.get("episodes")):
                continue
            rstatus = remote.get("status")
            rprog = remote.get("progress") or 0
            total = remote.get("episodes") or u.get("total")
            if rw is not None:
                if highest <= 0:
                    continue
                if rstatus == "COMPLETED":
                    # Auto-flip Completed -> Rewatching on rewatch progress
                    # (skip on finale/1-ep movie so completion popup handles it).
                    if total and highest >= total:
                        continue
                    patches[aid] = {"status": "REPEATING", "progress": highest}
                    sync.outbox_enqueue(aid, patch=patches[aid], verify={"add": False, "rewatch": True})
                    continue
                if highest <= rprog:
                    continue
            else:
                if rstatus == "REPEATING" and only is not None:
                    # Manual REPEATING without a local rewatch run: never jump
                    # from 0 straight to the old finale because episodes are watched=1.
                    only_nums = [n for ep, n in u["eps"] if ep["id"] in only and ep["watched"]]
                    highest = max(only_nums) if only_nums else 0
                if highest <= rprog:
                    continue
            # Always verify against a fresh list before sending so a stale cache
            # (up to 15 min old) never lowers progress raised elsewhere (S2-sync-5).
            verify = {"add": False, **({"rewatch": True} if rw is not None else {})}
            # Starting a show that sits on Planning moves it to Watching,
            # the way AniList's own site does (the API keeps the status).
            start = rstatus == "PLANNING"
            if sync.outbox_pending_for(aid) and not start:
                # Offline E5 then E6: fold the newer count into the queued
                # progress-only row; behind the user's own edit it queues
                # as its own row instead of being dropped.
                if sync.outbox_queue_progress(aid, highest, verify=verify):
                    patches[aid] = {"progress": highest}
                continue
            patches[aid] = {"status": "CURRENT", "progress": highest} if start else {"progress": highest}
            sync.outbox_enqueue(aid, patch=patches[aid], verify=verify)
            continue
        # Unlisted: consent-gated auto-add, and only an entry the user
        # actually watched part of — never the whole franchise at once.
        # Never auto-add from a public_only fallback read (private entries look unlisted, S2-sync-3).
        if not add or cached.get("public_only") or not highest or sync.outbox_pending_for(aid) or not mapping.unit_fits(u, u.get("total")):
            continue
        patches[aid] = {"status": "CURRENT", "progress": highest}
        sync.outbox_enqueue(aid, patch=patches[aid])
    if not patches:
        return None
    return next(iter(patches.values())) if len(patches) == 1 else patches


def _track_blind(s, only, add):
    """anilist_track_show without a fresh list (AniList unreachable, TODO
    58): queue each entry's highest watched episode as a verify row — the
    flush checks it against the live list before sending (sync.outbox_verify),
    so a guess never lowers progress or adds an entry unasked."""
    active_rw = rewatches_all()
    patches = {}
    for u in mapping.release_units(s):
        if only is not None and not any(ep["id"] in only for ep, _ in u["eps"]):
            continue
        aid = u["media_id"]
        rw = active_rw.get(f"aid:{aid}")
        if rw is not None:
            watched = [int(n) for n in rw["done"] if isinstance(n, (int, float)) and float(n).is_integer() and n >= 1]
        else:
            watched = [n for ep, n in u["eps"] if ep["watched"]]
        if not watched or not mapping.unit_fits(u, u.get("total")):
            continue
        highest = max(watched)
        verify = {"add": add, **({"rewatch": True} if rw is not None else {})}
        if sync.outbox_pending_for(aid):
            if sync.outbox_queue_progress(aid, highest, verify=verify):
                patches[aid] = {"progress": highest}
            continue
        patches[aid] = {"progress": highest}
        sync.outbox_enqueue(aid, patch=patches[aid], verify=verify)
    if not patches:
        return None
    return next(iter(patches.values())) if len(patches) == 1 else patches


def auto_track_after_play(ep_id):
    """The Decision 5 automations, evaluated after PLAYBACK marks an
    episode watched (manual marks use their own path — TODO 6). Delegates
    to anilist_track_show with the automations' consent rules, for the
    played episode's entry only."""
    if not anilist.anilist_connected():
        return None
    s, ep = library.episode_by_id(ep_id)
    if not s or not ep:
        return None
    return anilist_track_show(streaming.trackable(s), only={ep["id"]})


def bulk_watched(show_id, season=None, watched=True, ids=None):
    """TODO 6 (Decision 27): mark every episode of one season — or the whole
    container — watched (or unwatched) in one go. This is bookkeeping for
    shows watched before the app existed, NOT playback: no completion event
    fires (Decision 25), manual marks use this separate path. The local
    facts flip first, then Decision 27's sync: each touched entry's
    published progress becomes its highest watched episode (release_units —
    unmapped seasons stay local), and unwatching stays local (AniList
    corrections stay on the entry panel). `ids` (multi-select) limits the
    mark to those episodes of the show. Returns a small report for the UI."""
    s = library.media_by_id(show_id)
    if not s:
        return {"error": "unknown show"}
    pick = set(ids) if ids is not None else None
    if season is not None:
        if not 0 <= season < len(s["seasons"]):
            return {"error": "no such season"}
        targets = [s["seasons"][season]]
    else:
        targets = s["seasons"]
    eps = [ep for sea in targets for ep in sea["episodes"] if pick is None or ep["id"] in pick]
    rw_ref = f"sid:{show_id}"
    rw = rewatch_get(rw_ref)
    count = len(eps)
    rw_synced = None
    if not rw:
        rest, rw_synced = _bulk_aid_rewatches(s, eps, pick, watched)
        if rest is not None:
            eps = rest
            if not eps:
                return {"ok": True, "episodes": count, "watched": bool(watched), "synced": rw_synced}
    if rw and (pick is not None or watched):
        with database.db() as c:
            for ep in eps:
                c.execute("UPDATE episodes SET position=0 WHERE id=?", (ep["id"],))
        updated = rewatch_mark(rw_ref, [ep["id"] for ep in eps], watched)
        all_ids = [ep["id"] for sea in s["seasons"] for ep in sea["episodes"]]
        if updated and all_ids and all(i in set(updated["done"]) for i in all_ids):
            rewatch_end(rw_ref)
        return {"ok": True, "episodes": len(eps), "watched": bool(watched), "synced": None}
    if rw and not watched:
        rewatch_end(rw_ref)
    with database.db() as c:
        for ep in eps:
            c.execute(
                # any mark drops the stop point: watched means done, unwatched starts over
                "INSERT INTO episodes(id,watched) VALUES(?,?)"
                " ON CONFLICT(id) DO UPDATE SET watched=excluded.watched, position=0",
                (ep["id"], int(bool(watched))))
    synced = None
    if watched:
        # The in-memory show still carries the pre-mark flags (the scan
        # happened before the writes) — reflect them so the sync sees the
        # fresh state. Unwatching stays local (Decision 27).
        for ep in eps:
            ep["watched"] = 1
        try:
            synced = anilist_track_show(streaming.trackable(s), manual=True, only={ep["id"] for ep in eps})
        except Exception as exc:
            util.log("bulk sync failed: %s" % exc)
    if rw_synced is not None:
        if synced is None:
            synced = rw_synced
        elif isinstance(synced, dict) and isinstance(rw_synced, dict):
            synced = {**rw_synced, **synced}
    return {"ok": True, "episodes": count, "watched": bool(watched),
            "synced": synced}


def _bulk_aid_rewatches(s, eps, pick, watched):
    """bulk_watched for a matched show: its rewatches run per entry
    ("aid:<id>", as playback records them), not per folder. Episodes of an
    entry with an active run are marked in the run (watched facts stay) and
    synced to AniList/MAL when watched=True (P8-features-5, matching the
    franchise page); an unwatch of a whole season ends the run. Returns
    (episodes left for the ordinary mark or None, synced)."""
    track = streaming.trackable(s)
    runs = {}
    for ep in eps:
        unit, n = mapping.unit_of_episode(track, ep["id"])
        if unit and n is not None:
            runs.setdefault(f"aid:{unit['media_id']}", []).append((ep, n))
    active = {ref: items for ref, items in runs.items() if rewatch_get(ref)}
    if not active:
        return None, None
    if pick is None and not watched:
        for ref in active:
            rewatch_end(ref)
        return eps, None
    in_run = set()
    for ref, items in active.items():
        with database.db() as c:
            for ep, _ in items:
                c.execute("UPDATE episodes SET position=0 WHERE id=?", (ep["id"],))
        rewatch_mark(ref, [n for _, n in items], watched)
        in_run.update(ep["id"] for ep, _ in items)
    synced = None
    if watched and in_run:
        # Sync BEFORE rewatch_maybe_complete ends the run, so _track sees the
        # active rewatch and flips COMPLETED -> REPEATING / advances progress.
        try:
            synced = anilist_track_show(track, manual=True, only=in_run)
        except Exception as exc:
            util.log("bulk rewatch sync failed: %s" % exc)
        for ref, items in active.items():
            last = max(items, key=lambda x: x[1])[0]["id"]
            try:
                rewatch_maybe_complete(last)
            except Exception as exc:
                util.log("rewatch completion failed: %s" % exc)
    return [ep for ep in eps if ep["id"] not in in_run], synced


def completion_for_episode(ep_id, version=0):
    """Decision 25's trigger, evaluated after a PLAYBACK session completes an
    episode (never after manual marking — separate code path). Fires when
    the finished episode is the final one of its own entry (release_units:
    S2's finale completes S2's entry, whatever folder it sits in) and the
    disk copy fits that entry. Unmapped seasons stay silent, and entries
    with an unknown total (airing) can't fire until the total is known."""
    s, ep = library.episode_by_id(ep_id)
    if not s or not ep:
        return
    unit, n = mapping.unit_of_episode(streaming.trackable(s), ep_id)
    if not unit:
        return
    aid = unit["media_id"]
    total, title = None, None
    cached = anilist.anilist_cache_read()
    if cached:
        for e in cached.get("entries", []):
            if e.get("id") == aid:
                total, title = e.get("episodes"), e.get("title")
                break
    total = total or unit.get("total")
    if not total or n != total or not mapping.unit_fits(unit, total):
        return
    _completion_event(aid, title or (s.get("meta") or {}).get("title") or s["title"])
    with _completion_lock:
        latest = next((e for e in reversed(_completion_pending) if e["media_id"] == aid), None)
    if latest:
        try:
            from . import player
            nxt = player.next_season_play(ep_id, version=version)
        except Exception:
            nxt = None
        if nxt:
            with _completion_lock:
                _completion_next[(aid, latest["count"])] = nxt


def set_watched(eid, watched):
    info = rewatch_ref_for_episode(eid)
    if info and rewatch_get(info[0]):
        with database.db() as c:
            c.execute("UPDATE episodes SET position=0 WHERE id=?", (eid,))
        rewatch_mark(info[0], [info[1]], bool(watched))
        if watched:
            # P8-features-5: manual rewatch marks sync from both show pages
            # before rewatch_maybe_complete closes the run.
            if info[0].startswith("aid:"):
                try:
                    s, _ = library.episode_by_id(eid)
                    if s:
                        anilist_track_show(streaming.trackable(s), manual=True, only={eid})
                except Exception as exc:
                    util.log("rewatch sync failed: %s" % exc)
            # A mark that finishes the run ends it, as finishing playback does.
            try:
                rewatch_maybe_complete(eid)
            except Exception as exc:
                util.log("rewatch completion failed: %s" % exc)
        return
    with database.db() as c:
        c.execute("INSERT INTO episodes(id,watched) VALUES(?,?) ON CONFLICT(id) DO UPDATE SET watched=excluded.watched, position=0",
                  (eid, int(watched)))


def reset_progress(eid):
    with database.db() as c:
        c.execute("UPDATE episodes SET position=0, watched=0, last_played=NULL WHERE id=?", (eid,))
