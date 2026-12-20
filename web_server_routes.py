"""HTTP route implementation for the SWTOR Parser local web UI.

The public compatibility API remains in :mod:`web_server`; this module owns
the request handler and its route logic.
"""

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import log_watcher
import storage
from local_only import LocalOnlyHandler
from rotation_analysis import rotation_segments

from web_server_helpers import (
    CorpusState, _safe_encounter_id, build_ability_breakdown, build_history_detail,
    build_history_list, build_live_snapshot,
)

STATIC_DIR = Path(__file__).resolve().parent / "web_ui"
SHARED_CSS = Path(__file__).resolve().parent / "analysis" / "static" / "app.css"

# How many other pulls of the same boss get laid over this one. Each is a
# re-read of that pull's slice of its log, so this bounds the cost.
BURNDOWN_MAX_OTHERS = 14


def _burndown_overlay(tracker, idx: int) -> dict:
    """This pull's boss-HP curve plus the curves of other history pulls of
    the SAME boss entity, for pull-over-pull comparison. Candidates are
    narrowed by label first (imported pulls are labelled with their boss)
    so we don't re-read unrelated trash pulls."""
    from analysis import burndown
    this = tracker.history[idx]
    mine = burndown.build_burndown(this.log_path, this.start_line, this.end_line)
    if not mine["entity"]:
        return {"entity": None, "pulls": []}
    pulls = [dict(mine, pull=idx + 1, current=True)]
    labelled = bool(this.label) and this.label != "Unknown fight"
    candidates = []
    for i in range(len(tracker.history) - 1, -1, -1):
        e = tracker.history[i]
        if i == idx or not e.log_path or e.start_line is None or e.end_line is None:
            continue
        if labelled and e.label != this.label:
            continue
        candidates.append(i)
        if len(candidates) >= BURNDOWN_MAX_OTHERS:
            break
    for i in candidates:
        e = tracker.history[i]
        try:
            other = burndown.build_burndown(e.log_path, e.start_line, e.end_line, entity=mine["entity"])
        except OSError:
            continue
        # A real pull of the boss starts near full HP. A series that opens low
        # is the dead boss's body (or a fight joined late) showing up in a
        # later pull, which would only add a meaningless stub to the chart.
        if other["series"] and other["series"][0][1] >= 90:
            pulls.append(dict(other, pull=i + 1, current=False))
    pulls.sort(key=lambda p: p["pull"])
    return {"entity": mine["entity"], "pulls": pulls}


def _corpus_burndown(idx: dict, session: dict, start_line: int, end_line: int) -> dict:
    """Deep Dive's version of the burndown: this pull's boss-HP curve over the
    other indexed pulls of the SAME boss (any session, newest first, capped),
    labelled by date since corpus pulls have no History number."""
    from analysis import burndown, corpus
    mine = burndown.build_burndown(session["path"], start_line, end_line)
    if not mine["entity"]:
        return {"entity": None, "pulls": []}
    here = next((e for e in session.get("encounters", [])
                 if e.get("start_line") == start_line and e.get("end_line") == end_line), None)
    label = lambda s, e: f"{s.get('date') or '?'} {(e.get('start_ts') or '')[:5]}".strip()
    pulls = [dict(mine, label=label(session, here or {}), current=True)]
    boss_id = here.get("boss_id") if here else None
    if boss_id:
        others = [(s, e) for s, e in corpus.boss_encounters(idx, boss_id)
                  if not (s.get("file") == session.get("file") and e.get("start_line") == start_line)]
        for s, e in reversed(others):                  # newest first
            if len(pulls) > BURNDOWN_MAX_OTHERS or not s.get("path"):
                continue
            try:
                other = burndown.build_burndown(s["path"], e["start_line"], e["end_line"],
                                                entity=mine["entity"])
            except OSError:
                continue
            if other["series"] and other["series"][0][1] >= 90:    # see _burndown_overlay
                pulls.append(dict(other, label=label(s, e), current=False))
    return {"entity": mine["entity"], "pulls": pulls}


def _review_json(path, start_line, end_line, outcome, boss, digests, anonymize: bool) -> dict:
    """The post-wipe review for one pull. The survival analysis is the slow
    part (it re-reads the pull and, on first use, loads the corpus-wide
    loadouts); phrasing it is not."""
    from analysis import review, survival
    report = survival.analyze_survival(path, start_line, end_line, outcome)
    return review.build_review(report, boss, digests, review.Aliaser() if anonymize else None)


def _page_args(qs) -> dict:
    """offset/limit from a query string; junk falls back to the defaults
    (log_view clamps the range itself)."""
    out = {}
    for key in ("offset", "limit"):
        try:
            out[key] = int(qs.get(key, [""])[0])
        except (ValueError, IndexError):
            pass
    return out


def _load_with_prefs(bundled_boss_dir, user_boss_dir):
    import boss_definitions as bd
    definitions = bd.load_definitions(bundled_boss_dir, user_boss_dir)
    bd.apply_timer_prefs(definitions, storage.load_timer_prefs())
    return definitions


def _definition_file(enc_id, directory):
    """The file in `directory` that defines encounter `enc_id`, or None.
    Usually {id}.json, but a few bundled fights are filed under a different
    name than their id (a_e_k.json holds "a&e_k"), which made them 404 in the
    editor -- so on a miss, look inside the files for the id."""
    if directory is None or not directory.exists():
        return None
    direct = directory / f"{enc_id}.json"
    if direct.exists():
        return direct
    for path in sorted(directory.glob("*.json")):
        try:
            if json.loads(path.read_text(encoding="utf-8")).get("id") == enc_id:
                return path
        except (json.JSONDecodeError, OSError, AttributeError):
            continue
    return None


def _bundled_changed(enc_id, user_boss_dir, bundled_boss_dir, bases) -> bool:
    """True when a customised copy was made from a bundled file that has
    since changed. False when it can't be known (no recorded base)."""
    import boss_definitions as bd
    recorded = bases.get(enc_id)
    if not recorded or not (user_boss_dir / f"{enc_id}.json").exists():
        return False
    bundled = _definition_file(enc_id, bundled_boss_dir)
    now = bd.definition_fingerprint(bundled) if bundled else None
    return now is not None and now != recorded


def make_handler(tracker, timer_engine, boss_state, taunt_tracker, overlay_manager, status,
                  update_holder=None, request_shutdown=None, character_settings=None,
                  bundled_boss_dir=None, user_boss_dir=None):
    # One per server, so the index is loaded once and shared across
    # requests rather than re-read from disk on every poll.
    corpus_state = CorpusState()
    # Has each live wipe's review ready before anyone asks for it (the banner).
    from wipe_watch import WipeWatcher, make_analyser
    wipe_watcher = WipeWatcher(tracker, make_analyser(
        lambda: boss_state.definitions if boss_state else None, corpus_state.digests))
    from parsely_upload import BulkUploadState
    bulk_upload = BulkUploadState()

    class Handler(LocalOnlyHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass  # keep the console clean

        # ---------------------------------------------------------- utils

        def _send(self, body: bytes, ctype: str, status: int = 200):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionAbortedError):
                pass

        def _json(self, obj, status: int = 200):
            self._send(json.dumps(obj).encode("utf-8"), "application/json; charset=utf-8", status)

        def _static(self, path: Path, ctype: str):
            if not path.exists():
                self._send(b"not found", "text/plain", 404)
                return
            self._send(path.read_bytes(), ctype)

        def _body_json(self) -> dict:
            length = int(self.headers.get("Content-Length", 0) or 0)
            if length == 0:
                return {}
            try:
                return json.loads(self.rfile.read(length).decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return {}

        def _upload_result_json(self, result):
            if result.success:
                return {"success": True, "link": result.link}
            return {"success": False, "error": result.error or "Unknown error"}

        def _parsely_settings_from_body(self, body: dict) -> dict:
            existing = storage.load_parsely_settings()
            return {
                "username": (body.get("username") or "").strip(),
                "password": body.get("password") or "",
                "guild": (body.get("guild") or "").strip(),
                "guild_log": bool(body.get("guild_log", existing.get("guild_log", False))),
                "visibility": int(body.get("visibility", existing.get("visibility", 1))),
            }

        def _import_pulls(self, sources, merged: bool):
            """Adds replayed pulls to History, skipping any already there.
            Returns (imported, skipped, duplicates, labels)."""
            def key(e):
                # A merged pull has no line range; when it started identifies it.
                if e.log_path is None and e.start_line is None and e.real_start_time is not None:
                    return round(e.real_start_time, 3), round(e.duration(), 3)
                return e.log_path, e.start_line, e.end_line

            existing = {key(e) for e in tracker.history}
            imported = skipped = duplicates = 0
            labels = []
            for pulls in sources:
                for pull in pulls:
                    encounter = pull["encounter"]
                    if sum(p.damage_done for p in encounter.players.values()) <= 0:
                        skipped += 1
                        continue
                    k = key(encounter)
                    if k in existing and k != (None, None, None):
                        duplicates += 1
                        continue
                    encounter.label = pull["boss_name"] or "Unknown fight"
                    if merged:
                        encounter.label += " (merged)"
                    tracker.add_imported_encounter(encounter)
                    storage.append_history_entry(encounter)
                    existing.add(k)
                    imported += 1
                    labels.append(encounter.label)
            return imported, skipped, duplicates, labels

        def _save_custom_rules(self):
            custom_rules = [r for r in timer_engine.rules if r.category == "custom"]
            storage.save_timer_rules(custom_rules)

        # ------------------------------------------------------------ GET

        def do_GET(self):
            u = urlparse(self.path)
            parts = [p for p in u.path.split("/") if p]

            if u.path in ("/", "/index.html"):
                return self._static(STATIC_DIR / "index.html", "text/html; charset=utf-8")
            if u.path == "/app.js":
                return self._static(STATIC_DIR / "app.js", "application/javascript; charset=utf-8")
            if u.path == "/app.css":
                return self._static(SHARED_CSS, "text/css; charset=utf-8")

            if u.path == "/api/live":
                snap = build_live_snapshot(tracker, timer_engine, boss_state, taunt_tracker, status)
                snap["wipe"] = wipe_watcher.poll()
                return self._json(snap)

            if u.path == "/api/update":
                # update_holder.result is set once, in the background, by
                # the startup check in main.py -- this just returns whatever
                # it currently is (None until that check completes, or
                # forever if it found nothing newer / couldn't reach GitHub).
                result = update_holder.result if update_holder else None
                if result is None:
                    return self._json({"available": False})
                return self._json({"available": True, **result})

            # ---------------------------------------------------------------
            # Deep Dive: the corpus-wide views. Everything under here reads
            # the cached index built from the WHOLE CombatLogs folder, not
            # this session's History -- "how have we done on this boss over
            # months", not "what happened in the pull I just did".
            if u.path == "/api/corpus/status":
                return self._json(corpus_state.status())

            if u.path == "/api/corpus/bosses":
                idx = corpus_state.index()
                if idx is None:
                    return self._json({"built": False, "bosses": []})
                from analysis import corpus
                return self._json({"built": True, "bosses": corpus.boss_summary(idx)})

            if u.path == "/api/corpus/players":
                idx = corpus_state.index()
                if idx is None:
                    return self._json({"built": False, "players": []})
                from analysis import corpus
                return self._json({"built": True, "players": corpus.players_seen(idx)})

            if u.path == "/api/corpus/pulls":
                idx = corpus_state.index()
                if idx is None:
                    return self._json({"built": False, "pulls": []})
                from analysis import corpus
                boss_id = (parse_qs(u.query).get("boss_id", [""])[0]).strip() or None
                pulls = []
                for session, enc in corpus.boss_encounters(idx, boss_id):
                    pulls.append({
                        "file": session.get("file"),
                        "date": session.get("date"),
                        "time": session.get("time"),
                        "boss": enc.get("boss"),
                        "boss_id": enc.get("boss_id"),
                        "outcome": enc.get("outcome"),
                        "duration": enc.get("duration"),
                        "deaths": enc.get("deaths"),
                        "start_line": enc.get("start_line"),
                        "end_line": enc.get("end_line"),
                        "players": enc.get("players", []),
                    })
                # Newest first: a raid wants last night before last year.
                pulls.sort(key=lambda p: (p["date"] or "", p["time"] or ""), reverse=True)
                return self._json({"built": True, "pulls": pulls})

            if u.path == "/api/corpus/patterns":
                # What keeps happening on one boss, across every logged wipe.
                qs = parse_qs(u.query)
                boss_id = (qs.get("boss_id", [""])[0]).strip()
                if not boss_id:
                    return self._json({"error": "boss_id is required"}, 400)
                idx = corpus_state.index()
                if idx is None:
                    return self._json({"built": False})
                from analysis import corpus, patterns, review
                row = next((e for _s, e in corpus.boss_encounters(idx, boss_id)), None)
                if row is None:
                    return self._json({"error": "no such boss in the index"}, 404)
                digests = corpus_state.digests()
                if digests is None:
                    return self._json({"built": True, "ready": False, "boss": row["boss"]})
                boss = row["boss"]
                wipes = sum(1 for p in digests if p["boss"] == boss and p["outcome"] == "wipe" and p["deaths"])
                report = patterns.boss_patterns(digests, boss)
                if report and qs.get("anonymize", [""])[0] == "1":
                    report = patterns.alias_report(report, review.Aliaser())
                return self._json({"built": True, "ready": True, "boss": boss, "wipes": wipes,
                                   "min_wipes": patterns.MIN_WIPES, "patterns": report})

            if u.path == "/api/corpus/trend":
                # Validate the request BEFORE looking at index state: a
                # malformed call is malformed whether or not anything has
                # been indexed, and answering it 200 with an empty series
                # tells the caller their query was fine when it wasn't.
                qs = parse_qs(u.query)
                player = (qs.get("player", [""])[0]).strip()
                if not player:
                    return self._json({"error": "player is required"}, 400)
                metric = (qs.get("metric", ["dps"])[0]).strip() or "dps"
                if metric not in ("dps", "hps", "dtps", "deaths"):
                    return self._json({"error": "unknown metric"}, 400)
                boss_id = (qs.get("boss_id", [""])[0]).strip() or None
                idx = corpus_state.index()
                if idx is None:
                    return self._json({"built": False, "series": []})
                from analysis import corpus
                return self._json({"built": True, "metric": metric,
                                    "series": corpus.player_trend(idx, player, boss_id, metric)})

            # Deep Dive on one corpus pull. Same forensics/timeline the
            # History tab already shows, but addressed by (file, line range)
            # from the index instead of a History row. The file is resolved
            # THROUGH the index rather than trusted from the query string --
            # this is a localhost server with no auth, and joining a
            # caller-supplied name onto a directory is how you get path
            # traversal.
            if u.path in ("/api/corpus/deaths", "/api/corpus/timeline", "/api/corpus/summary",
                          "/api/corpus/effects", "/api/corpus/log", "/api/corpus/burndown",
                          "/api/corpus/review"):
                qs = parse_qs(u.query)
                fname = (qs.get("file", [""])[0]).strip()
                try:
                    start_line = int(qs.get("start", [""])[0])
                    end_line = int(qs.get("end", [""])[0])
                except (TypeError, ValueError, IndexError):
                    return self._json({"error": "start and end are required"}, 400)
                idx = corpus_state.index()
                if idx is None:
                    return self._json({"error": "corpus index not built yet"}, 409)
                session = next((s for s in idx.get("sessions", [])
                                if s.get("file") == fname), None)
                if session is None or not session.get("path"):
                    return self._json({"error": "no such log in the index"}, 404)
                path = session["path"]
                try:
                    if u.path == "/api/corpus/deaths":
                        from analysis import forensics
                        reports = forensics.analyze_deaths(path, start_line, end_line)
                        return self._json({"reports": reports,
                                            "summary": forensics.summarize_deaths(reports)})
                    if u.path == "/api/corpus/timeline":
                        from analysis import timeline
                        return self._json(timeline.build_timeline(path, start_line, end_line))
                    if u.path == "/api/corpus/effects":
                        from analysis import effects
                        return self._json(effects.build_effect_uptime(path, start_line, end_line))
                    if u.path == "/api/corpus/burndown":
                        return self._json(_corpus_burndown(idx, session, start_line, end_line))
                    if u.path == "/api/corpus/review":
                        here = next((e for e in session.get("encounters", [])
                                     if e.get("start_line") == start_line and e.get("end_line") == end_line), {})
                        return self._json(_review_json(
                            path, start_line, end_line, here.get("outcome"), here.get("boss"),
                            corpus_state.digests(), qs.get("anonymize", [""])[0] == "1"))
                    if u.path == "/api/corpus/log":
                        from analysis import log_view
                        return self._json(log_view.build_log_page(
                            path, start_line, end_line, q=qs.get("q", [""])[0],
                            kind=qs.get("kind", [""])[0], **_page_args(qs)))
                    from analysis import fight_summary
                    defs = boss_state.definitions if boss_state else None
                    return self._json(fight_summary.build_fight_summary(
                        path, start_line, end_line, defs))
                except OSError as exc:
                    return self._json({"error": str(exc)}, 500)

            if u.path == "/api/history":
                return self._json(build_history_list(tracker))

            if u.path == "/api/history/compare":
                qs = parse_qs(u.query)
                try:
                    idx_a = int(qs.get("a", [""])[0]) - 1
                    idx_b = int(qs.get("b", [""])[0]) - 1
                except (TypeError, ValueError, IndexError):
                    return self._json({"error": "invalid pull numbers"}, 400)
                detail_a = build_history_detail(tracker, idx_a)
                detail_b = build_history_detail(tracker, idx_b)
                if detail_a is None or detail_b is None:
                    return self._json({"error": "no such pull"}, 404)
                return self._json({"a": detail_a, "b": detail_b})

            # /api/history/<idx>
            if len(parts) == 3 and parts[:2] == ["api", "history"] and parts[2].isdigit():
                idx = int(parts[2]) - 1
                detail = build_history_detail(tracker, idx)
                if detail is None:
                    return self._json({"error": "no such pull"}, 404)
                return self._json(detail)

            # /api/history/<idx>/player/<name>
            if (len(parts) == 5 and parts[:2] == ["api", "history"] and parts[2].isdigit()
                    and parts[3] == "player"):
                idx = int(parts[2]) - 1
                if not (0 <= idx < len(tracker.history)):
                    return self._json({"error": "no such pull"}, 404)
                breakdown = build_ability_breakdown(tracker.history[idx], unquote(parts[4]), boss_state)
                if breakdown is None:
                    return self._json({"error": "no such player"}, 404)
                return self._json(breakdown)

            # /api/history/<idx>/deaths and /api/history/<idx>/timeline -- same
            # (log_path, start_line, end_line) re-read the corpus browser's
            # forensics/timeline views already use, just pointed at a pull
            # from live/imported History instead of the corpus index.
            if (len(parts) == 4 and parts[:2] == ["api", "history"] and parts[2].isdigit()
                    and parts[3] in ("deaths", "timeline", "summary", "effects", "log", "burndown", "review")):
                idx = int(parts[2]) - 1
                if not (0 <= idx < len(tracker.history)):
                    return self._json({"error": "no such pull"}, 404)
                encounter = tracker.history[idx]
                if not encounter.log_path or encounter.start_line is None or encounter.end_line is None:
                    return self._json({"error": "This pull doesn't have line-range data "
                                                 "(imported/merged, or recorded before this feature)."}, 404)
                try:
                    if parts[3] == "deaths":
                        from analysis import forensics
                        reports = forensics.analyze_deaths(encounter.log_path, encounter.start_line,
                                                             encounter.end_line)
                        return self._json({"reports": reports, "summary": forensics.summarize_deaths(reports)})
                    elif parts[3] == "timeline":
                        from analysis import timeline
                        return self._json(timeline.build_timeline(encounter.log_path, encounter.start_line,
                                                                    encounter.end_line))
                    elif parts[3] == "effects":
                        from analysis import effects
                        return self._json(effects.build_effect_uptime(
                            encounter.log_path, encounter.start_line, encounter.end_line))
                    elif parts[3] == "burndown":
                        return self._json(_burndown_overlay(tracker, idx))
                    elif parts[3] == "review":
                        anonymize = parse_qs(u.query).get("anonymize", [""])[0] == "1"
                        ready = wipe_watcher.cached_review(encounter.log_path, encounter.start_line,
                                                           encounter.end_line, anonymize)
                        if ready is not None:
                            return self._json(ready)
                        from analysis import fight_summary
                        defs = boss_state.definitions if boss_state else None
                        fs = fight_summary.build_fight_summary(
                            encounter.log_path, encounter.start_line, encounter.end_line, defs)
                        return self._json(_review_json(
                            encounter.log_path, encounter.start_line, encounter.end_line,
                            fs.get("outcome"), fs.get("boss_name"), corpus_state.digests(), anonymize))
                    elif parts[3] == "log":
                        from analysis import log_view
                        qs = parse_qs(u.query)
                        return self._json(log_view.build_log_page(
                            encounter.log_path, encounter.start_line, encounter.end_line,
                            q=qs.get("q", [""])[0], kind=qs.get("kind", [""])[0], **_page_args(qs)))
                    else:
                        from analysis import fight_summary
                        defs = boss_state.definitions if boss_state else None
                        return self._json(fight_summary.build_fight_summary(
                            encounter.log_path, encounter.start_line, encounter.end_line, defs,
                        ))
                except OSError as exc:
                    return self._json({"error": str(exc)}, 500)

            # /api/history/<idx>/player/<name>/rotation?keyword=...
            # Splits the pull into segments bounded by every occurrence of
            # `keyword` and shows this player's own cast sequence + DPS/EHPS/
            # crit% within each -- re-parses the raw log's own line range on
            # demand rather than being backed by stored per-event data (see
            # stats.rotation_segments' own comment on why).
            if (len(parts) == 6 and parts[:2] == ["api", "history"] and parts[2].isdigit()
                    and parts[3] == "player" and parts[5] == "rotation"):
                idx = int(parts[2]) - 1
                if not (0 <= idx < len(tracker.history)):
                    return self._json({"error": "no such pull"}, 404)
                encounter = tracker.history[idx]
                if not encounter.log_path or encounter.start_line is None or encounter.end_line is None:
                    return self._json({"error": "This pull doesn't have line-range data "
                                                 "(imported/merged, or recorded before this feature)."}, 404)
                keyword = (parse_qs(u.query).get("keyword", [""])[0]).strip()
                if not keyword:
                    return self._json({"error": "keyword is required"}, 400)
                try:
                    lo = encounter.start_line or 1
                    hi = encounter.end_line or float("inf")
                    with open(encounter.log_path, "r", encoding="cp1252", errors="replace") as f:
                        lines = [line for i, line in enumerate(f, 1) if lo <= i <= hi]
                except OSError as exc:
                    return self._json({"error": str(exc)}, 500)
                player_name = unquote(parts[4])
                # Only apply the known Alacrity% when it's actually THIS
                # player's own rotation being analyzed -- for a teammate's,
                # we don't know their alacrity, so rotation_segments() falls
                # back to the unscaled base GCD rather than guess.
                alacrity_pct = (
                    character_settings.alacrity_pct
                    if character_settings is not None and character_settings.character == player_name
                    else 0.0
                )
                segments = rotation_segments(lines, player_name, keyword, alacrity_pct=alacrity_pct)
                if not segments:
                    return self._json({"error": f'"{keyword}" doesn\'t occur at least twice in this pull '
                                                 "(need two occurrences to bound a segment)."}, 404)
                return self._json({"segments": segments})

            if u.path == "/api/timer_rules":
                custom = [r for r in timer_engine.rules if r.category == "custom"]
                return self._json([
                    {"index": i, "keyword": r.keyword, "label": r.label,
                     "duration": r.duration_seconds, "warn": r.warn_seconds_before,
                     "voice": r.voice_alert, "audio_path": r.audio_path,
                     "countdown_from": r.countdown_from, "alert_at_stacks": r.alert_at_stacks}
                    for i, r in enumerate(custom)
                ])

            if u.path == "/api/overlays":
                return self._json(overlay_manager.overlay_state())

            if u.path == "/api/overlay_profiles":
                return self._json(overlay_manager.list_profiles())

            if u.path == "/api/overlay_profiles/auto":
                return self._json(storage.load_auto_profile_rules())

            if u.path == "/api/parsely/bulk":
                return self._json(bulk_upload.snapshot())

            if u.path == "/api/parsely_settings":
                settings = dict(storage.load_parsely_settings())
                settings.pop("password", None)  # never echo the stored password back
                return self._json(settings)

            if u.path == "/api/cleanup_settings":
                return self._json(storage.load_cleanup_settings())

            if u.path == "/api/audio_settings":
                return self._json(storage.load_audio_settings())

            if u.path == "/api/character_settings":
                # None until the local player's been identified from the
                # log (see boss_intelligence.BossEncounterState) -- the
                # frontend shows a "not detected yet" state for that case
                # rather than a misleading 0%.
                if character_settings is None:
                    return self._json({"character": None, "alacrity_pct": 0.0})
                return self._json({
                    "character": character_settings.character,
                    "alacrity_pct": character_settings.alacrity_pct,
                })

            if u.path == "/api/encounters":
                if user_boss_dir is None or bundled_boss_dir is None:
                    return self._json({"error": "encounter editor not configured"}, 501)
                definitions = boss_state.definitions if boss_state else {}
                muted = storage.load_audio_settings().get("encounter_muted", {})
                prefs = storage.load_timer_prefs()
                bases = storage.load_bundled_bases()
                return self._json([
                    {
                        "id": d.id, "name": d.name, "boss_names": d.boss_names,
                        "phase_count": len(d.phases), "timer_count": len(d.timers),
                        "source": "user" if (user_boss_dir / f"{d.id}.json").exists() else "bundled",
                        # Your customised copy was made from an older bundled
                        # version than the one shipped now, so it's missing
                        # whatever was fixed since. Only claimed when we
                        # recorded which version it was made from.
                        "bundled_changed": _bundled_changed(d.id, user_boss_dir, bundled_boss_dir, bases),
                        "pref_count": len(prefs.get(d.id, {})),
                        # per-encounter sound toggle lives on this row so it's
                        # where you're already looking at the fight
                        "muted": bool(muted.get(d.id, False)),
                    }
                    for d in definitions.values()
                ])

            if len(parts) == 4 and parts[:2] == ["api", "encounters"] and parts[3] == "prefs":
                if user_boss_dir is None or bundled_boss_dir is None:
                    return self._json({"error": "encounter editor not configured"}, 501)
                enc_id = _safe_encounter_id(unquote(parts[2]))
                if not enc_id:
                    return self._json({"error": "invalid encounter id"}, 400)
                path = _definition_file(enc_id, user_boss_dir) or _definition_file(enc_id, bundled_boss_dir)
                if path is None:
                    return self._json({"error": "no such encounter"}, 404)
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError) as exc:
                    return self._json({"error": str(exc)}, 500)
                mine = storage.load_timer_prefs().get(enc_id, {})
                rows = []
                for t in raw.get("timers", []):
                    key = t.get("id") or t.get("label")
                    rows.append({
                        "key": key, "label": t.get("label", key),
                        "duration_seconds": t.get("duration_seconds"),
                        "voice_alert": t.get("voice_alert", True),
                        "warn_seconds_before": t.get("warn_seconds_before", 0.0),
                        "pref": mine.get(key, {}),
                    })
                return self._json({"id": enc_id, "name": raw.get("name", enc_id), "timers": rows})

            if len(parts) == 3 and parts[:2] == ["api", "encounters"]:
                if user_boss_dir is None or bundled_boss_dir is None:
                    return self._json({"error": "encounter editor not configured"}, 501)
                enc_id = _safe_encounter_id(unquote(parts[2]))
                if not enc_id:
                    return self._json({"error": "invalid encounter id"}, 400)
                path = _definition_file(enc_id, user_boss_dir) or _definition_file(enc_id, bundled_boss_dir)
                if path is None:
                    return self._json({"error": "no such encounter"}, 404)
                try:
                    return self._json(json.loads(path.read_text(encoding="utf-8")))
                except (json.JSONDecodeError, OSError) as exc:
                    return self._json({"error": str(exc)}, 500)

            return self._send(b"not found", "text/plain", 404)

        # ----------------------------------------------------------- POST

        def do_POST(self):
            u = urlparse(self.path)
            parts = [p for p in u.path.split("/") if p]
            body = self._body_json()

            if u.path == "/api/corpus/rebuild":
                # force defaults True: the usual reason to press this is
                # "the numbers look wrong", and an incremental pass would
                # keep serving whatever cached rows are the problem. A
                # plain refresh for newly-played sessions passes force=false.
                force = bool(body.get("force", True))
                if not corpus_state.rebuild(force=force):
                    return self._json({"error": "a rebuild is already running"}, 409)
                return self._json({"started": True})

            if u.path == "/api/timer_rules":
                from timers import TimerRule
                try:
                    alert_at_stacks = max(0, int(body.get("alert_at_stacks") or 0))
                except (TypeError, ValueError):
                    alert_at_stacks = 0
                try:
                    duration = float(body.get("duration"))
                except (TypeError, ValueError):
                    # A stack alert starts no countdown, so it needs no duration.
                    if alert_at_stacks <= 0:
                        return self._json({"error": "invalid duration"}, 400)
                    duration = 0.0
                keyword = (body.get("keyword") or "").strip()
                if not keyword:
                    return self._json({"error": "keyword required"}, 400)
                label = (body.get("label") or "").strip() or keyword
                try:
                    warn = float(body.get("warn") or 0.0)
                except (TypeError, ValueError):
                    warn = 0.0
                try:
                    countdown_from = max(0, int(body.get("countdown_from") or 0))
                except (TypeError, ValueError):
                    countdown_from = 0
                audio_path = (body.get("audio_path") or "").strip() or None
                rule = TimerRule(
                    keyword=keyword, label=label, duration_seconds=duration,
                    voice_alert=bool(body.get("voice", True)), warn_seconds_before=warn,
                    audio_path=audio_path, countdown_from=countdown_from,
                    alert_at_stacks=alert_at_stacks,
                )
                timer_engine.add_rule(rule)
                self._save_custom_rules()
                return self._json({"ok": True})

            if u.path == "/api/timer_rules/delete":
                try:
                    display_index = int(body.get("index"))
                except (TypeError, ValueError):
                    return self._json({"error": "invalid index"}, 400)
                # timer_engine.rules mixes boss/cooldown/custom rules together
                # (boss/cooldown ones registered first by main.py) -- the
                # index the web page shows is 0-based among CUSTOM rules
                # only, so it has to be mapped to its real position, not
                # used directly against the full list.
                custom_indices = [i for i, r in enumerate(timer_engine.rules) if r.category == "custom"]
                if not (0 <= display_index < len(custom_indices)):
                    return self._json({"error": "no such rule"}, 404)
                timer_engine.remove_rule(custom_indices[display_index])
                self._save_custom_rules()
                return self._json({"ok": True})

            if u.path == "/api/overlays/toggle":
                overlay_manager.toggle_overlay(body.get("key", ""))
                return self._json({"ok": True})

            if u.path == "/api/overlays/lock":
                overlay_manager.set_lock(bool(body.get("locked", False)))
                return self._json({"ok": True})

            if u.path == "/api/overlays/opacity":
                try:
                    float(body.get("opacity"))
                except (TypeError, ValueError):
                    return self._json({"error": "opacity must be a number between 0.25 and 1"}, 400)
                if not overlay_manager.set_overlay_opacity(body.get("key", ""), body.get("opacity")):
                    return self._json({"error": "unknown overlay or invalid opacity"}, 400)
                return self._json({"ok": True})

            if u.path == "/api/overlays/lock_hotkey":
                error = overlay_manager.set_lock_hotkey(body.get("combo"))
                if error:
                    return self._json({"error": error}, 400)
                return self._json({"ok": True, "lock_hotkey": overlay_manager.overlay_state()["lock_hotkey"]})

            if u.path == "/api/overlays/clear":
                overlay_manager.clear_all()
                return self._json({"ok": True})

            if u.path == "/api/overlay_profiles/save":
                name = (body.get("name") or "").strip()
                if not name:
                    return self._json({"error": "name required"}, 400)
                overlay_manager.save_profile(name)
                return self._json({"ok": True})

            if u.path == "/api/overlay_profiles/apply":
                name = (body.get("name") or "").strip()
                if not name:
                    return self._json({"error": "name required"}, 400)
                overlay_manager.apply_profile(name)
                return self._json({"ok": True})

            if u.path == "/api/overlay_profiles/auto":
                rules = body.get("rules")
                if not isinstance(rules, list):
                    return self._json({"error": "rules must be a list"}, 400)
                return self._json({"ok": True, "rules": storage.save_auto_profile_rules(rules)})

            if u.path == "/api/overlay_profiles/delete":
                name = (body.get("name") or "").strip()
                if not name:
                    return self._json({"error": "name required"}, 400)
                overlay_manager.delete_profile(name)
                return self._json({"ok": True})

            if u.path == "/api/character_settings":
                if character_settings is None or character_settings.character is None:
                    return self._json({"error": "No character detected yet -- "
                                                 "start watching a live log first."}, 400)
                try:
                    pct = float(body.get("alacrity_pct"))
                except (TypeError, ValueError):
                    return self._json({"error": "alacrity_pct must be a number"}, 400)
                if pct < 0:
                    return self._json({"error": "alacrity_pct can't be negative"}, 400)
                character_settings.set_alacrity_pct(pct)
                return self._json({"ok": True, "alacrity_pct": pct})

            if u.path == "/api/parsely_settings":
                settings = self._parsely_settings_from_body(body)
                # a blank password field means "keep what's already saved",
                # not "erase the stored password" -- the web form never
                # shows the real password back (see the GET handler), so an
                # empty submit is ambiguous with "user cleared it on purpose"
                # and keeping the old value is the safer default.
                if not settings["password"]:
                    settings["password"] = storage.load_parsely_settings().get("password", "")
                storage.save_parsely_settings(settings)
                return self._json({"ok": True})

            if u.path == "/api/cleanup_settings":
                try:
                    retention_days = float(body.get("retention_days", 0))
                except (TypeError, ValueError):
                    return self._json({"error": "invalid retention_days"}, 400)
                if retention_days < 0:
                    return self._json({"error": "retention_days can't be negative"}, 400)
                settings = storage.load_cleanup_settings()
                settings["retention_days"] = retention_days
                storage.save_cleanup_settings(settings)
                return self._json({"ok": True})

            if u.path == "/api/audio_settings":
                import audio
                current = storage.load_audio_settings()
                if "muted" in body:
                    current["muted"] = bool(body["muted"])
                for field in ("category_muted", "layer_muted"):
                    incoming = body.get(field)
                    if isinstance(incoming, dict):
                        # Only keys we already know -- an unrecognised
                        # category/layer would be silently dead weight.
                        for key in current[field]:
                            if key in incoming:
                                current[field][key] = bool(incoming[key])
                incoming = body.get("encounter_muted")
                if isinstance(incoming, dict):
                    # Free-form keys (boss definition ids), so accept any --
                    # but drop the falses so the file stays sparse.
                    merged = dict(current.get("encounter_muted", {}))
                    for boss_id, val in incoming.items():
                        if val:
                            merged[str(boss_id)] = True
                        else:
                            merged.pop(str(boss_id), None)
                    current["encounter_muted"] = merged
                storage.save_audio_settings(current)
                # Takes effect on the very next alert -- no restart needed,
                # same live-apply pattern the tester's feedback specifically
                # asked for ("no sound option to enable or disable").
                audio.apply_settings(current)
                return self._json(current)

            if u.path == "/api/cleanup_now":
                import log_archive
                log_dir = log_watcher.find_log_dir()
                if not log_dir:
                    return self._json({"error": "couldn't find your CombatLogs folder"}, 404)
                settings = storage.load_cleanup_settings()
                retention_days = settings.get("retention_days") or 0
                if retention_days <= 0:
                    return self._json({"error": "set a retention period above 0 first"}, 400)
                archived = log_archive.archive_old_logs(log_dir, retention_days)
                settings["last_run"] = datetime.now(timezone.utc).isoformat()
                settings["last_archived_count"] = len(archived)
                storage.save_cleanup_settings(settings)
                return self._json({"ok": True, "archived_count": len(archived)})

            if u.path == "/api/parsely/bulk":
                from parsely_upload import BULK_MAX_FILES, upload_file
                raw = body.get("paths")
                if not isinstance(raw, list) or not raw:
                    return self._json({"error": "no files selected"}, 400)
                if len(raw) > BULK_MAX_FILES:
                    return self._json({"error": f"pick at most {BULK_MAX_FILES} files at a time"}, 400)
                paths = []
                for p in raw:
                    pp = Path(str(p))
                    # Combat logs only: this takes paths from the request, and
                    # shouldn't be a way to send arbitrary files off the machine.
                    if pp.suffix.lower() != ".txt":
                        return self._json({"error": f"{pp.name} is not a .txt combat log"}, 400)
                    paths.append(str(pp))
                settings = storage.load_parsely_settings()
                notes = body.get("notes") or None
                upload_one = lambda path: upload_file(
                    path, visibility=settings["visibility"], notes=notes,
                    username=settings["username"] or None, password=settings["password"] or None,
                    guild=settings["guild"] or None, guild_log=settings["guild_log"],
                )
                if not bulk_upload.start(paths, upload_one):
                    return self._json({"error": "a bulk upload is already running"}, 409)
                return self._json({"started": True, "total": len(paths)})

            if u.path == "/api/parsely/bulk/cancel":
                bulk_upload.cancel()
                return self._json({"ok": True})

            if u.path == "/api/parsely/upload_path":
                from parsely_upload import upload_file
                path = body.get("path")
                if not path:
                    return self._json({"success": False, "error": "no file selected"})
                settings = storage.load_parsely_settings()
                result = upload_file(
                    path, visibility=settings["visibility"], notes=body.get("notes") or None,
                    username=settings["username"] or None, password=settings["password"] or None,
                    guild=settings["guild"] or None, guild_log=settings["guild_log"],
                )
                return self._json(self._upload_result_json(result))

            if u.path == "/api/parsely/upload_current":
                path = tracker.current_log_path
                if not path:
                    return self._json({"success": False,
                                        "error": "No active log file yet -- get into combat first."})
                from parsely_upload import upload_file
                settings = storage.load_parsely_settings()
                result = upload_file(
                    path, visibility=settings["visibility"], notes=body.get("notes") or None,
                    username=settings["username"] or None, password=settings["password"] or None,
                    guild=settings["guild"] or None, guild_log=settings["guild_log"],
                )
                return self._json(self._upload_result_json(result))

            # /api/history/<idx>/upload
            if (len(parts) == 4 and parts[:2] == ["api", "history"] and parts[2].isdigit()
                    and parts[3] == "upload"):
                idx = int(parts[2]) - 1
                if not (0 <= idx < len(tracker.history)):
                    return self._json({"error": "no such pull"}, 404)
                encounter = tracker.history[idx]
                if not encounter.log_path or encounter.start_line is None or encounter.end_line is None:
                    return self._json({
                        "success": False,
                        "error": "This pull doesn't have line-range data (recorded before this "
                                 "feature, or an imported/merged log) -- can't upload just this pull.",
                    })
                from parsely_upload import upload_encounter
                settings = storage.load_parsely_settings()
                result = upload_encounter(
                    encounter.log_path, encounter.start_line, encounter.end_line,
                    area_entered_line=encounter.area_entered_line,
                    visibility=settings["visibility"], notes=body.get("notes") or None,
                    username=settings["username"] or None, password=settings["password"] or None,
                    guild=settings["guild"] or None, guild_log=settings["guild_log"],
                )
                return self._json(self._upload_result_json(result))

            if u.path in ("/api/import/merge", "/api/import/session"):
                from analysis.corpus import replay_events, replay_pulls
                paths = body.get("paths") or []
                if not paths:
                    return self._json({"error": "no files selected"}, 400)
                definitions = boss_state.definitions if boss_state else {}
                # One log has nothing to merge with: same as a session import.
                merging = u.path == "/api/import/merge" and len(paths) > 1
                note = ""
                try:
                    if merging:
                        from log_merger import merge_events
                        merged = merge_events(paths)
                        sources = [replay_events(merged.events, definitions,
                                                 midnight_epoch=0.0 if merged.has_date else None)]
                        if merged.used < 2:
                            return self._json({"imported": 0, "message": (
                                "These logs don't show the same fight, so there is nothing to merge. "
                                "Use \"Import an old session log\" to add them separately.")})
                        if merged.left_out:
                            note = (" Left out, no fight in common with the others: "
                                    + ", ".join(merged.left_out) + ".")
                    else:
                        sources = (replay_pulls(path, definitions) for path in paths)
                    result = self._import_pulls(sources, merging)
                except OSError as exc:
                    return self._json({"error": str(exc)}, 500)
                imported, skipped, duplicates, labels = result
                if imported == 0:
                    reason = "already in History" if duplicates else "no real fights found"
                    return self._json({
                        "imported": 0,
                        "message": f"Nothing new to import from the selected file(s) ({reason}).{note}",
                    })
                preview = ", ".join(labels[:5]) + ("..." if len(labels) > 5 else "")
                extra = f", {duplicates} already imported" if duplicates else ""
                return self._json({
                    "imported": imported,
                    "message": f"Imported {imported} pull(s) from {merged.used if merging else len(paths)} file(s) "
                               f"({skipped} trivial slivers skipped{extra}): {preview}. See History tab.{note}",
                })

            if u.path == "/api/anonymize_log":
                from anonymize import anonymize_file, anonymized_path
                source = (body.get("path") or "").strip()
                if not source:
                    return self._json({"error": "no file selected"}, 400)
                source_path = Path(source)
                if not source_path.exists():
                    return self._json({"error": "file not found"}, 404)
                dest_path = anonymized_path(source_path)
                try:
                    name_map = anonymize_file(str(source_path), str(dest_path))
                except OSError as exc:
                    return self._json({"error": str(exc)}, 500)
                return self._json({
                    "ok": True, "dest_path": str(dest_path), "players_replaced": len(name_map),
                })

            if len(parts) == 4 and parts[:2] == ["api", "encounters"] and parts[3] == "prefs":
                if user_boss_dir is None or bundled_boss_dir is None:
                    return self._json({"error": "encounter editor not configured"}, 501)
                enc_id = _safe_encounter_id(unquote(parts[2]))
                if not enc_id:
                    return self._json({"error": "invalid encounter id"}, 400)
                import boss_definitions as bd
                everything = storage.load_timer_prefs()
                everything[enc_id] = body.get("timers") or {}
                everything = storage.save_timer_prefs(everything)
                if boss_state is not None:
                    boss_state.definitions = _load_with_prefs(bundled_boss_dir, user_boss_dir)
                return self._json({"ok": True, "pref_count": len(everything.get(enc_id, {}))})

            if u.path == "/api/encounters":
                if user_boss_dir is None or bundled_boss_dir is None:
                    return self._json({"error": "encounter editor not configured"}, 501)
                import boss_definitions as bd
                enc_id = _safe_encounter_id(body.get("id") or "")
                if not enc_id:
                    return self._json({"error": "id required"}, 400)
                try:
                    bd._definition_from_dict(body)
                except (KeyError, TypeError, ValueError) as exc:
                    return self._json({"error": f"invalid encounter definition: {exc}"}, 400)
                user_boss_dir.mkdir(parents=True, exist_ok=True)
                already_custom = (user_boss_dir / f"{enc_id}.json").exists()
                (user_boss_dir / f"{enc_id}.json").write_text(
                    json.dumps(body, indent=2), encoding="utf-8"
                )
                # Remember which bundled version this copy came from, the first
                # time only -- later edits are still based on that version.
                bundled_file = _definition_file(enc_id, bundled_boss_dir)
                fp = bd.definition_fingerprint(bundled_file) if bundled_file else None
                if fp and not already_custom:
                    bases = storage.load_bundled_bases()
                    bases[enc_id] = fp
                    storage.save_bundled_bases(bases)
                if boss_state is not None:
                    boss_state.definitions = _load_with_prefs(bundled_boss_dir, user_boss_dir)
                return self._json({"ok": True})

            if u.path == "/api/encounters/delete":
                if user_boss_dir is None:
                    return self._json({"error": "encounter editor not configured"}, 501)
                enc_id = _safe_encounter_id(body.get("id") or "")
                path = user_boss_dir / f"{enc_id}.json"
                if not enc_id or not path.exists():
                    return self._json({"error": "no such user encounter"}, 404)
                path.unlink()
                bases = storage.load_bundled_bases()
                if bases.pop(enc_id, None) is not None:
                    storage.save_bundled_bases(bases)
                # Your per-timer preferences are deliberately NOT cleared:
                # going back to the bundled fight keeps your tweaks.
                if boss_state is not None:
                    boss_state.definitions = _load_with_prefs(bundled_boss_dir, user_boss_dir)
                return self._json({"ok": True})

            if u.path == "/api/update/apply":
                # Blocks on the download (a few seconds for a ~20MB zip) --
                # acceptable for a one-off, explicitly user-triggered action;
                # the frontend shows a "Downloading..." state for it. The
                # actual file swap happens in a detached helper AFTER this
                # process exits (see updater.py's module docstring for why
                # it can't happen from inside the running app) -- so once
                # this returns success, the window closes shortly after via
                # request_shutdown, on a short delay so this HTTP response
                # has time to actually reach the browser first.
                import updater
                result = update_holder.result if update_holder else None
                if not result:
                    return self._json({"error": "No update is available."}, 400)
                try:
                    staged = updater.prepare_update(result.get("zip_url"), result.get("sha256_url"))
                    updater.stage_relaunch(staged)
                except updater.UpdateError as exc:
                    return self._json({"error": str(exc)}, 500)
                if request_shutdown is not None:
                    threading.Timer(1.0, request_shutdown).start()
                # log_path lets the UI point at something concrete if the
                # window closes and nothing comes back -- the swap itself
                # happens after this process is gone, so this response is
                # the last chance to tell the user where to look.
                return self._json({"success": True, "log_path": str(updater.update_log_path())})

            return self._send(b"not found", "text/plain", 404)

    return Handler
